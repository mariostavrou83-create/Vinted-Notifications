"""Private encrypted buyer sessions with optional bounded security checks."""

import base64
import fcntl
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager, nullcontext
from copy import copy
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
from cryptography.fernet import Fernet, InvalidToken

import db
from search_settings import connection
import vinted_autobuy
from vinted_accounts import account_key, account_table, client_account, current_role, separated
from vinted_http import API_HEADERS, NAVIGATION_HEADERS, BrowserSession
from vinted_timing import (
    log_duration,
    log_response_timing,
    request_operation,
    timed_operation,
)

BASE = "https://www.vinted.co.uk"
PICKUP_BASE = "https://api.vinted.co.uk"
NOTIFICATIONS_PATH = "/inbox-notifications/v1/notifications"
ORDER_LIST_PATH = "/escrow-orders/api/v2/current-user/escrow-orders"
# Requests preserves Domain=www.vinted.co.uk as .www.vinted.co.uk. Both
# representations are scoped to the canonical buyer host, not another site.
COOKIE_DOMAINS = frozenset(
    {"www.vinted.co.uk", ".www.vinted.co.uk", "vinted.co.uk", ".vinted.co.uk"}
)
logger = logging.getLogger(__name__)
AUTH_STAGES = {
    "saved_session": "Saved buyer session",
    "homepage": "Vinted homepage",
    "sign_in": "Vinted sign-in endpoint",
    "renewal": "Vinted session renewal",
    "identity": "Vinted account verification",
    "request": "Vinted request",
    "pickup_points": "Vinted pickup points",
}
AUTH_REASONS = {
    "saved_session": "The bot could not restore the saved Vinted session. The buyer connection needs attention.",
    "security_challenge": "Vinted requires a security check for this connection. Check your proxy and CapSolver settings, then check the connection again.",
    "csrf": "Vinted rejected the sign-in security token. Your password has not been confirmed.",
    "credentials": "Vinted did not accept the sign-in credentials or the session has expired.",
    "account_restricted": "Vinted reports an account restriction. Check the account on Vinted before trying to connect it.",
    "forbidden": "Vinted refused the request (HTTP 403), without a recognised reason. This does not establish whether your password is correct.",
    "api_cookie_scope": "This saved connection does not include an access cookie that applies to Vinted's API host. Reconnect using the original Vinted browser cookies; a manually pasted token cannot supply their original scope. No API request was sent.",
    "rate_limited": "Vinted requested a cooldown. Wait before trying again.",
    "unreadable": "Vinted returned a response the bot could not read.",
    "session_refresh": "Vinted requested renewal of the saved buyer session.",
    "renewal_failed": "Vinted could not renew the saved buyer session. Its renewal request or response needs checking. No purchase or payment was started.",
    "renewal_cooldown": "Saved session renewal is cooling down after an earlier failure. Wait before trying again. No checkout or payment was started.",
    "renewal_blocked": "Saved session renewal is paused after an earlier refusal. Check the buyer connection in Connections. No checkout or payment was started.",
    "refresh_rejected": "Vinted rejected the saved refresh credential. Reconnect your Vinted buyer in Connections. No purchase or payment was started.",
    "account_changed": "Vinted verified a different buyer account. Reconnect the account already linked here. No purchase or payment was started.",
    "signin_redirect": "Vinted redirected this session to sign-in. Reconnect your buyer account.",
    "redirect": "Vinted redirected this account request instead of confirming it. The bot stopped without following the redirect.",
    "home_redirect": "Vinted redirected this request to its homepage instead of confirming the account.",
    "network": "Vinted did not confirm this request. Check your account before retrying.",
    "http_error": "Vinted did not accept this request.",
    "not_confirmed": "Vinted has not confirmed the buyer connection.",
    "endpoint_reached": "The sign-in endpoint accepted the connection and rejected the empty diagnostic request. Your account and password have not been tested.",
    "connected": "Vinted verified the buyer account.",
    "renewed": "Vinted accepted session renewal. Account verification is reported separately.",
    "verification_code": "Vinted sent a sign-in code. Enter it in the verification box below.",
}


class _CSRFDocument(HTMLParser):
    """Read canonical metadata and named bootstrap JSON, never seller text."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta = []
        self.invalid_meta = False
        self.in_body = False
        self.current = None
        self.bootstraps = []

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            self.in_body = True
        if tag == "meta" and not self.in_body:
            names = [value for key, value in attrs if key == "name"]
            if any(isinstance(value, str) and value.lower() == "csrf-token" for value in names):
                contents = [value for key, value in attrs if key == "content"]
                if len(names) != 1 or len(contents) != 1:
                    self.invalid_meta = True
                else:
                    self.meta.append(contents[0])
        if tag == "script":
            ids = [value for key, value in attrs if key == "id"]
            if ids == ["__NEXT_DATA__"] and not any(key == "src" for key, _ in attrs):
                self.current = []

    def handle_data(self, value):
        if self.current is not None:
            self.current.append(value)

    def handle_endtag(self, tag):
        if tag == "script" and self.current is not None:
            if len(self.bootstraps) < 8:
                self.bootstraps.append("".join(self.current))
            self.current = None


def _csrf_bootstrap_values(text):
    """Decode complete JSON values and fixed config containers only."""
    def unique_fields(pairs):
        value = {}
        for key, entry in pairs:
            if key in value:
                raise ValueError("Duplicate bootstrap field")
            value[key] = entry
        return value

    value = text
    for _ in range(3):
        if not isinstance(value, str):
            break
        try:
            value = json.loads(value, object_pairs_hook=unique_fields)
        except (ValueError, TypeError, RecursionError):
            return []
    if not isinstance(value, dict):
        return []
    scopes = [value]
    for path in (
        ("config",), ("runtimeConfig",), ("publicRuntimeConfig",),
        ("props", "pageProps"), ("props", "pageProps", "config"),
    ):
        current = value
        for key in path:
            current = current.get(key) if isinstance(current, dict) else None
        if isinstance(current, dict):
            scopes.append(current)
    return [
        scope[key] for scope in scopes
        for key in ("CSRF_TOKEN", "csrf_token", "csrfToken") if key in scope
    ]


def csrf_from_html(html):
    if not isinstance(html, str) or len(html) > 4 * 1024 * 1024:
        return None
    if html.lstrip().startswith(("{", "[", '"')):
        # A complete JSON document is not HTML. Do not turn markup embedded
        # inside a quoted description into a canonical metadata element.
        values = _csrf_bootstrap_values(html)
    else:
        parser = _CSRFDocument()
        try:
            parser.feed(html)
            parser.close()
        except (ValueError, RecursionError):
            return None
        if parser.invalid_meta:
            return None
        values = parser.meta
        if not values:
            for bootstrap in parser.bootstraps:
                values.extend(_csrf_bootstrap_values(bootstrap))
            if not values:
                # Keep the existing quoted Next.js bootstrap compatibility
                # until its current live container shape is independently
                # confirmed. Canonical metadata above is authoritative. This
                # compatibility path is not a trusted-container parser.
                quoted = html
                for _ in range(3):
                    quoted = quoted.replace('\\"', '"')
                values = re.findall(
                    r'"(?:CSRF_TOKEN|csrf_token|csrfToken)"\s*:\s*"([A-Za-z0-9._~+/=-]{16,1024})"',
                    quoted,
                    re.IGNORECASE,
                )
    if not values or any(
        not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]{16,1024}", value)
        for value in values
    ):
        return None
    return values[0] if len(set(values)) == 1 else None


def api_error_code(value):
    """Retain only bounded numeric API evidence, never arbitrary provider text."""
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,4}", value):
        value = int(value)
    return value if type(value) is int and 0 <= value <= 1000 else None


class BuyerError(ValueError):
    def __init__(
        self,
        message,
        status=None,
        *,
        reason="not_confirmed",
        stage="request",
        retry_after=0,
        api_code=None,
    ):
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.stage = stage
        self.retry_after = retry_after
        self.api_code = api_error_code(api_code)


def token_expiry_timestamp(value):
    """Unverified claim for scheduling only; never proof of authentication."""
    if not isinstance(value, str) or len(value) > 8192:
        return None
    parts = value.split(".")
    if len(parts) != 3 or len(parts[1]) > 4096:
        return None
    try:
        claims = json.loads(
            base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        )
        expiry = claims.get("exp") if isinstance(claims, dict) else None
        if type(expiry) not in (int, float) or not 0 <= expiry <= 4102444800:
            return None
        return expiry
    except (ValueError, TypeError, UnicodeError):
        return None


def token_expiry_hint(value):
    """Diagnostic only: an unverified expiry claim never confirms authentication."""
    expiry = token_expiry_timestamp(value)
    if expiry is None:
        return "unknown"
    return "expired" if expiry <= time.time() else "not_expired"


def security_challenge(response, data=None):
    """Classify explicit challenge signals without storing challenge URLs or cookies."""
    if isinstance(data, dict):
        for key in ("url", "captcha_url", "challenge_url"):
            value = data.get(key)
            if not isinstance(value, str):
                continue
            try:
                host = urlsplit(value).hostname or ""
            except ValueError:
                continue
            if host == "captcha-delivery.com" or host.endswith(".captcha-delivery.com"):
                return True
        if data.get("error") in ("captcha_required", "verification_required"):
            return True
    text = getattr(response, "text", "")
    if not isinstance(text, str):
        return False
    # Only inspect HTML for these phrases; never interpret credential values in JSON.
    text = text[:65536].lower()
    return ("<html" in text or "<script" in text) and any(
        term in text
        for term in (
            "verify you are human",
            "captcha-delivery.com",
            "checking your browser",
        )
    )


def homepage_data(response):
    """Decode only a bounded JSON denial; successful HTML is not JSON data."""
    text = getattr(response, "text", "")
    if response.status_code == 403 and isinstance(text, str) and len(text) <= 65536:
        try:
            value = json.loads(text)
            return value if isinstance(value, dict) else None
        except (ValueError, RecursionError):
            pass
    return None


def response_error(response, data, stage):
    """Map a Vinted failure to fixed, non-secret diagnostics. Never echo its body."""
    status = response.status_code
    values, messages, fields, shape = [], [], set(), set()
    pending, inspected = [(data, 0)], 0
    # Gateways and newer web endpoints can wrap errors in an object. Inspect
    # only fixed error/container keys, with a bound; never log arbitrary keys,
    # values, token fields or the response text.
    while pending and inspected < 40:
        inspected += 1
        value, depth = pending.pop()
        if depth > 4:
            continue
        if isinstance(value, list):
            pending.extend((entry, depth + 1) for entry in value[:20])
        elif isinstance(value, dict):
            for key in (
                "code",
                "error",
                "error_code",
                "errorCode",
                "message_code",
                "messageCode",
            ):
                if key in value:
                    shape.add(key)
                    values.append(value[key])
            for key in (
                "message",
                "message_code",
                "messageCode",
                "error",
                "error_description",
                "errorDescription",
                "detail",
                "title",
                "reason",
                "value",
            ):
                if key in value:
                    shape.add(key)
                    messages.append(value[key])
            if isinstance(value.get("field"), str):
                fields.add(value["field"])
            for key in ("error", "errors", "data", "payload", "response", "details"):
                child = value.get(key)
                if isinstance(child, (list, dict)):
                    shape.add(key)
                    pending.append((child, depth + 1))
            errors = value.get("errors")
            if isinstance(errors, dict):
                fields.update(key for key in errors if isinstance(key, str))
                messages.extend(v for v in errors.values() if isinstance(v, str))
    codes = {value.lower() for value in values if isinstance(value, str)}
    numbers = [
        (
            int(value)
            if isinstance(value, str) and re.fullmatch(r"[0-9]{1,4}", value)
            else value
        )
        for value in values
    ]
    numeric_code = next(
        (value for value in numbers if type(value) is int and 0 <= value <= 1000), None
    )
    fields.intersection_update(
        {
            "refresh_token",
            "access_token",
            "client_id",
            "scope",
            "grant_type",
            "csrf_token",
            "password",
            "username",
            "email",
            "device_id",
        }
    )
    hints = " ".join(
        value[:1024].lower() for value in messages if isinstance(value, str)
    )
    known_codes = codes & {
        "invalid_csrf_token",
        "csrf_token_invalid",
        "csrf_error",
        "invalid_token",
        "invalid_grant",
        "invalid_refresh_token",
        "refresh_token_expired",
        "session_expired",
        "authentication_required",
        "unauthorized",
        "unauthenticated",
        "bad_request",
        "forbidden",
        "captcha_required",
        "verification_required",
    }
    redirect = redirect_reason(response)
    logger.info(
        "Vinted response: stage=%s http=%s redirect=%s body=%s "
        "api_code=%s fields=%s csrf_hint=%s refresh_hint=%s required_hint=%s "
        "invalid_hint=%s expired_hint=%s shape=%s code_type=%s known_code=%s auth_hint=%s message_type=%s message_category=%s",
        stage,
        status,
        redirect_target(response),
        "json" if isinstance(data, dict) else "other",
        numeric_code,
        ",".join(sorted(fields)) or "none",
        "csrf" in hints,
        "refresh_token" in fields
        or "refresh_token" in hints
        or "refresh token" in hints,
        any(word in hints for word in ("required", "missing", "blank")),
        "invalid" in hints,
        "expired" in hints,
        ",".join(sorted(shape)) or "other",
        type(data.get("code")).__name__ if isinstance(data, dict) else "none",
        ",".join(sorted(known_codes)) or "other",
        any(
            word in hints
            for word in ("authenticat", "unauthor", "log in", "logged in", "login")
        ),
        type(data.get("message")).__name__ if isinstance(data, dict) else "none",
        (
            {
                "bad request": "bad_request",
                "unauthorized": "unauthorized",
                "forbidden": "forbidden",
            }.get(data["message"].strip().lower(), "other")
            if isinstance(data, dict) and isinstance(data.get("message"), str)
            else "non_text"
        ),
    )
    if status == 429:
        reason = "rate_limited"
    elif (
        security_challenge(response, data)
        or redirect == "security_challenge"
        or codes & {"captcha_required", "verification_required"}
    ):
        reason = "security_challenge"
    elif redirect:
        reason = redirect
    elif codes & {"invalid_csrf_token", "csrf_token_invalid", "csrf_error"}:
        reason = "csrf"
    elif codes & {"user_blocked", "account_blocked", "account_restricted"}:
        reason = "account_restricted"
    elif (
        numeric_code == 100
        or codes
        & {
            "invalid_grant",
            "invalid_credentials",
            "invalid_password",
            "invalid_username",
            "invalid_token",
            "invalid_refresh_token",
            "refresh_token_expired",
            "session_expired",
            "authentication_required",
            "unauthorized",
            "unauthenticated",
        }
        or status == 401
    ):
        reason = "credentials"
    elif status == 403:
        reason = "forbidden"
    elif data is None:
        reason = "unreadable"
    else:
        reason = "http_error"
    retry_after = 0
    wait = getattr(response, "headers", {}).get("Retry-After")
    if isinstance(wait, str) and len(wait) < 128:
        try:
            retry_after = (
                float(wait)
                if wait.isdigit()
                else parsedate_to_datetime(wait).timestamp() - time.time()
            )
            if not math.isfinite(retry_after) or retry_after < 0:
                retry_after = 0
        except (ValueError, TypeError, OverflowError):
            retry_after = 0
    return BuyerError(
        AUTH_REASONS[reason],
        status,
        reason=reason,
        stage=stage,
        retry_after=retry_after,
        api_code=numeric_code,
    )


def redirect_target(response):
    """Fixed labels only: no response paths, queries, userinfo or tokens in logs."""
    reason = redirect_reason(response)
    if reason is None:
        return "none"
    if reason != "redirect":
        return reason
    location = getattr(response, "headers", {}).get("Location", "")
    if not isinstance(location, str) or not location or len(location) > 4096:
        return "missing_or_invalid"
    if any(ord(char) <= 32 for char in location):
        return "missing_or_invalid"
    try:
        target = urlsplit(urljoin(BASE, location))
        if target.username or target.password:
            return "userinfo"
        if target.scheme != "https":
            return "non_https"
        if target.netloc == "www.vinted.co.uk":
            if target.path.rstrip("/") == "/catalog":
                return "uk_catalogue"
            return "same_origin_other_path"
        if target.netloc == "vinted.co.uk":
            return "uk_apex"
        return "other_origin"
    except ValueError:
        return "missing_or_invalid"


def redirect_reason(response):
    """Classify the official redirect without exposing its URL or following it."""
    if response.status_code not in (301, 302, 303, 307, 308):
        return None
    headers = getattr(response, "headers", {})
    location = headers.get("Location", "")
    if (
        not isinstance(location, str)
        or not location
        or len(location) > 4096
        or any(ord(char) <= 32 for char in location)
    ):
        return "redirect"
    try:
        target = urlsplit(urljoin(BASE, location))
        host = target.hostname or ""
        if host == "captcha-delivery.com" or host.endswith(".captcha-delivery.com"):
            return "security_challenge"
        if (
            target.scheme != "https"
            or target.netloc != "www.vinted.co.uk"
            or target.username
            or target.password
        ):
            return "redirect"
        if target.path.rstrip("/") == "/web/api/auth/refresh":
            return "session_refresh"
        if target.path == "/" or not target.path:
            return "home_redirect"
        if target.path.rstrip("/") in (
            "/member/login",
            "/login",
            "/web/api/auth/login",
        ):
            return "signin_redirect"
    except ValueError:
        pass
    return "redirect"


def record_auth(reason, stage="sign_in", status=None):
    # Only fixed labels and numeric HTTP status are persisted or logged.
    reason = (
        reason
        if isinstance(reason, str) and reason in AUTH_REASONS
        else "not_confirmed"
    )
    stage = stage if isinstance(stage, str) and stage in AUTH_STAGES else "request"
    status = status if type(status) is int and 100 <= status <= 599 else None
    checked = time.time()
    with closing(connection()) as conn, conn:
        conn.execute(
            f"UPDATE {account_table('vinted_buyer_access')} SET checked=?,reason=?,stage=?,http_status=? WHERE id=1",
            (checked, reason, stage, status),
        )
        if stage == "renewal":
            _write_auth_event(
                conn,
                {
                    "kind": "renewal",
                    "reason": reason,
                    "stage": stage,
                    "http_status": status,
                    "checked": checked,
                },
            )
    logger.info(
        "Vinted buyer access: stage=%s reason=%s http=%s role=%s",
        stage, reason, status, current_role(),
    )


AUTH_RESULT_KINDS = {
    "buyer_login": "Password sign-in",
    "buyer_session": "Existing session link",
    "buyer_verify": "Sign-in code",
    "renewal": "Saved session renewal",
}
AUTH_RESULT_FIELDS = frozenset({"kind", "reason", "stage", "http_status", "checked"})


def _auth_event(value):
    """Accept only non-secret, bounded metadata; never pass provider text through."""
    if not isinstance(value, dict) or set(value) != AUTH_RESULT_FIELDS:
        return None
    kind, reason, stage, checked, status = (
        value.get("kind"),
        value.get("reason"),
        value.get("stage"),
        value.get("checked"),
        value.get("http_status"),
    )
    if (
        not isinstance(kind, str)
        or kind not in AUTH_RESULT_KINDS
        or not isinstance(reason, str)
        or reason not in AUTH_REASONS
        or not isinstance(stage, str)
        or stage not in AUTH_STAGES
        or type(checked) not in (int, float)
        or not 0 <= checked <= 4102444800
        or not math.isfinite(checked)
        or (
            status is not None and (type(status) is not int or not 100 <= status <= 599)
        )
        or (kind == "renewal" and stage != "renewal")
        or (reason == "renewed" and kind != "renewal")
    ):
        return None
    return {
        "kind": kind,
        "reason": reason,
        "stage": stage,
        "http_status": status,
        "checked": checked,
    }


def _stored_auth_event(conn, key):
    key = account_key(key)
    row = conn.execute("SELECT value FROM parameters WHERE key=?", (key,)).fetchone()
    try:
        return _auth_event(json.loads(row[0])) if row else None
    except (ValueError, TypeError, RecursionError):
        return None


def _write_auth_event(conn, event):
    """A delayed old result cannot overwrite a newer result of the same kind."""
    event = _auth_event(event)
    if event is None:
        return False
    key = "buyer_auth_result_" + event["kind"]
    old = _stored_auth_event(conn, key)
    if old and old["checked"] >= event["checked"]:
        return False
    conn.execute(
        "INSERT OR REPLACE INTO parameters(key,value) VALUES (?,?)",
        (account_key(key), json.dumps(event, sort_keys=True, allow_nan=False)),
    )
    return True


def _public_auth_event(event):
    event = _auth_event(event)
    if event is None:
        return None
    try:
        display_zone = ZoneInfo("Europe/London")
    except ZoneInfoNotFoundError:
        display_zone = UTC
    message = AUTH_REASONS[event["reason"]]
    if event["kind"] == "buyer_login" and event["reason"] == "security_challenge":
        message = (
            "Vinted blocked this password sign-in with a security check. "
            "A CapSolver solution does not establish that Vinted accepted login. "
            "This does not establish that your password is wrong."
        )
    return {
        "kind": AUTH_RESULT_KINDS[event["kind"]],
        "kind_code": event["kind"],
        "reason": event["reason"],
        "message": message,
        "stage": AUTH_STAGES[event["stage"]],
        "stage_code": event["stage"],
        "http_status": event["http_status"],
        "checked_at": event["checked"],
        "checked": datetime.fromtimestamp(event["checked"], display_zone).strftime(
            "%d %b %Y, %H:%M:%S %Z"
        ),
    }


def record_connection_result(kind, reason, stage, status):
    """Keep each owner connection method separate from saved-session renewal."""
    if kind not in ("buyer_login", "buyer_session", "buyer_verify"):
        return
    result = {
        "kind": kind,
        "reason": (
            reason
            if isinstance(reason, str) and reason in AUTH_REASONS
            else "not_confirmed"
        ),
        "stage": (
            stage if isinstance(stage, str) and stage in AUTH_STAGES else "request"
        ),
        "http_status": status if type(status) is int and 100 <= status <= 599 else None,
        "checked": time.time(),
    }
    with closing(connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        _write_auth_event(conn, result)
        old = _stored_auth_event(conn, "buyer_connection_result")
        if not old or old["checked"] < result["checked"]:
            conn.execute(
                "INSERT OR REPLACE INTO parameters(key,value) VALUES (?,?)",
                (account_key("buyer_connection_result"), json.dumps(result, allow_nan=False)),
            )


def public_connection_result():
    with closing(connection()) as conn:
        event = _stored_auth_event(conn, "buyer_connection_result")
    return _public_auth_event(event) if event and event["kind"] != "renewal" else None


def public_auth_results():
    """Render distinct evidence, including legacy records, without credential values."""
    events = {}
    with closing(connection()) as conn:
        for kind in AUTH_RESULT_KINDS:
            event = _stored_auth_event(conn, "buyer_auth_result_" + kind)
            if event and event["kind"] == kind:
                events[kind] = event
        legacy = _stored_auth_event(conn, "buyer_connection_result")
        if legacy and legacy["kind"] not in events:
            events[legacy["kind"]] = legacy
        row = conn.execute(f"SELECT * FROM {account_table('vinted_buyer_access')} WHERE id=1").fetchone()
    results = {kind: _public_auth_event(event) for kind, event in events.items()}
    if row:
        # This shared row is never evidence of a password sign-in succeeding.
        access = _auth_event(
            {
                "kind": "renewal",
                "reason": row["reason"],
                "stage": "renewal",
                "http_status": row["http_status"],
                "checked": row["checked"],
            }
        )
        if access and row["stage"] == "renewal" and "renewal" not in results:
            results["renewal"] = _public_auth_event(access)
        elif access and row["stage"] in ("saved_session", "identity"):
            access["kind"], access["stage"] = "buyer_session", row["stage"]
            results["saved_check"] = _public_auth_event(access)
            results["saved_check"]["kind"] = "Saved account check"
    return results


def import_auth_results_once():
    """Import observed request metadata once; no login, solver or payment requests."""
    payload = os.getenv("MSJ_BUYER_AUTH_RESULTS_IMPORT_ON_START", "")
    if not isinstance(payload, str) or not payload or len(payload) > 16384:
        return False
    try:
        values = json.loads(payload)
    except (ValueError, TypeError, RecursionError):
        return False
    if not isinstance(values, list) or not 1 <= len(values) <= 16:
        return False
    events = [event for value in values if (event := _auth_event(value))]
    if not events:
        return False
    canonical = json.dumps(
        events, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    marker = (
        "buyer_auth_results_import_" + hashlib.sha256(canonical.encode()).hexdigest()
    )
    # Consume before writing metadata, so a restart cannot replay this import.
    with closing(connection()) as conn, conn:
        if (
            conn.execute(
                "INSERT OR IGNORE INTO parameters(key,value) VALUES (?, '1')", (marker,)
            ).rowcount
            != 1
        ):
            return False
    with closing(connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        for event in sorted(events, key=lambda value: value["checked"]):
            _write_auth_event(conn, event)
    return True


def migrate_payment_watch(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS vinted_payment_watch (
        item_id TEXT PRIMARY KEY, checkout_id TEXT NOT NULL, title TEXT NOT NULL,
        payment_due INTEGER NOT NULL, started REAL NOT NULL, next_check REAL NOT NULL,
        notice TEXT NOT NULL DEFAULT '')""")


def migrate(conn):
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {account_table('vinted_buyer')} (
        id INTEGER PRIMARY KEY CHECK(id=1), session BLOB, pending BLOB,
        login_attempt REAL NOT NULL DEFAULT 0, verified_at REAL,
        user_id TEXT, username TEXT, enabled INTEGER NOT NULL DEFAULT 0,
        max_total INTEGER NOT NULL DEFAULT 0, max_extra INTEGER NOT NULL DEFAULT 0,
        browser_info TEXT NOT NULL DEFAULT '{{}}')""")
    conn.execute(f"INSERT OR IGNORE INTO {account_table('vinted_buyer')}(id) VALUES (1)")
    buyer_columns = {row[1] for row in conn.execute(f"PRAGMA table_info({account_table('vinted_buyer')})")}
    for column, definition in (
        ("network", "BLOB"),
        ("pickup_mode", "TEXT NOT NULL DEFAULT 'saved'"),
        ("preferred_card_last4", "TEXT NOT NULL DEFAULT ''"),
    ):
        if column not in buyer_columns:
            conn.execute(f"ALTER TABLE {account_table('vinted_buyer')} ADD COLUMN {column} {definition}")
    conn.execute("""CREATE TABLE IF NOT EXISTS vinted_buy_attempts (
        item_id TEXT PRIMARY KEY, state TEXT NOT NULL, checkout_id TEXT,
        total INTEGER, message TEXT NOT NULL, updated REAL NOT NULL)""")
    migrate_payment_watch(conn)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(vinted_buy_attempts)")}
    for column in ("action_url", "buyer_id", "transaction_id"):
        if column not in columns:
            conn.execute(f"ALTER TABLE vinted_buy_attempts ADD COLUMN {column} TEXT")
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {account_table('vinted_buyer_access')} (
        id INTEGER PRIMARY KEY CHECK(id=1), last_probe REAL NOT NULL DEFAULT 0,
        checked REAL, reason TEXT, stage TEXT, http_status INTEGER)""")
    conn.execute(f"INSERT OR IGNORE INTO {account_table('vinted_buyer_access')}(id) VALUES (1)")
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {account_table('vinted_buyer_maintenance')} (
        id INTEGER PRIMARY KEY CHECK(id=1), session_fingerprint TEXT,
        retry_at REAL NOT NULL DEFAULT 0, blocked INTEGER NOT NULL DEFAULT 0)""")
    conn.execute(f"INSERT OR IGNORE INTO {account_table('vinted_buyer_maintenance')}(id) VALUES (1)")


@contextmanager
def exclusive(*, wait_seconds=0, background=False):
    # Seller calls use the buyer scope until the original account is separated.
    # A busy Home feed must never hold the independent buyer's session lock.
    role = current_role()
    path = Path(db.DB_PATH).resolve().parent / f"vinted-{role}.lock"
    from vinted_buyer_priority import purchase_waiter, yield_to_purchase
    from vinted_purchase_control import checkpoint

    priority = wait_seconds > 0 and not background and (role == "buyer" or vinted_autobuy.in_purchase())
    with purchase_waiter() if priority else nullcontext():
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            started = time.perf_counter()
            deadline = time.monotonic() + wait_seconds
            while True:
                checkpoint()
                if background:
                    yield_to_purchase()
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise BuyerError(
                            "A buyer request is already running. Please wait for it to finish.",
                            reason="busy",
                        ) from None
                    time.sleep(min(0.05, remaining))
            log_duration("buyer_lock_wait", started)
            yield
        finally:
            os.close(fd)


def cipher(*, create=True):
    path = Path(db.DB_PATH).resolve().parent / "vinted-buyer.key"
    if not create:
        return Fernet(path.read_bytes())
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        pass
    else:
        with os.fdopen(fd, "wb") as stream:
            stream.write(Fernet.generate_key())
    return Fernet(path.read_bytes())


def encrypt(data):
    return cipher().encrypt(json.dumps(data).encode())


def decrypt(data, *, existing_key_only=False):
    try:
        if not data:
            return None
        decryptor = cipher(create=False) if existing_key_only else cipher()
        return json.loads(decryptor.decrypt(data))
    except (InvalidToken, ValueError, TypeError):
        logger.warning("Vinted saved session unavailable: operation=decrypt")
        raise BuyerError(
            AUTH_REASONS["saved_session"], reason="saved_session", stage="saved_session"
        ) from None


def settings():
    with closing(connection()) as conn:
        row = dict(conn.execute(f"SELECT * FROM {account_table('vinted_buyer')} WHERE id=1").fetchone())
        access = dict(
            conn.execute(f"SELECT * FROM {account_table('vinted_buyer_access')} WHERE id=1").fetchone()
        )
        maintenance = dict(
            conn.execute(f"SELECT * FROM {account_table('vinted_buyer_maintenance')} WHERE id=1").fetchone()
        )
        renewal = _stored_auth_event(conn, "buyer_auth_result_renewal")
        rejected_identity = conn.execute(
            f"SELECT session_fingerprint,checked,stage,reason,http_status,recovery_pending FROM {account_table('vinted_connection_notice')} "
            "WHERE id=1 AND identity_rejected=1 AND buyer_id=? AND checked>=?",
            (row["user_id"], row["verified_at"]),
        ).fetchone()
        from vinted_buyer_events import checkout_health

        row["checkout_health"] = checkout_health(conn, row["user_id"])
    # No credential value is returned to a template or API caller.
    sealed = row.pop("session")
    row["connected"] = bool(sealed and row["verified_at"])
    row["connection_health"] = connection_health(
        sealed, row["verified_at"], access, renewal, maintenance, rejected_identity
    )
    row["password_saved"] = False
    pending = decrypt(row.pop("pending"))
    row["pending_code"] = bool(pending and pending.get("expires", 0) > time.time())
    row["reconnect_code"] = row["pending_code"] and bool(row["user_id"] and pending.get("reconnect_user_id") == row["user_id"])
    row.pop("browser_info")
    row.pop("network")
    config = network_configuration(validate=False)
    row["network"] = {
        "browser": True,
        "proxy": bool(config["proxy"]),
        "capsolver": bool(config["api_key"]),
        "enabled": config["enabled"],
    }
    row["access"] = {
        "reason": (
            access["reason"] if access["reason"] in AUTH_REASONS else "not_confirmed"
        ),
        "stage_code": access["stage"] if access["stage"] in AUTH_STAGES else "request",
        "message": AUTH_REASONS.get(access["reason"], ""),
        "stage": AUTH_STAGES.get(access["stage"], ""),
        "http_status": access["http_status"],
        "checked": access["checked"],
    }
    return row


def _display_auth_time(value):
    if (
        type(value) not in (int, float)
        or not 0 <= value <= 4102444800
        or not math.isfinite(value)
    ):
        return None
    try:
        display_zone = ZoneInfo("Europe/London")
    except ZoneInfoNotFoundError:
        display_zone = UTC
    return datetime.fromtimestamp(value, display_zone).strftime("%d %b %Y, %H:%M:%S %Z")


def connection_health(sealed, verified_at, access, renewal, maintenance, rejected_identity=None):
    """Historical storage is separate from the latest accepted account evidence."""
    verified_time = _display_auth_time(verified_at)
    saved = bool(sealed and verified_time)
    result = {
        "state": "verified" if saved else "not_connected",
        "message": (
            "The saved buyer was verified at the time shown. Vinted may require reconnection later."
            if saved
            else "Connect your Vinted buyer account."
        ),
        "last_verified_at": verified_at if verified_time else None,
        "last_verified": verified_time,
        "last_checked_at": None,
        "last_checked": None,
        "stage_code": None,
        "stage": None,
        "reason": None,
        "http_status": None,
        "retry_at": None,
        "retry_time": None,
        "maintenance_independent_of_buying": True,
    }
    if not saved:
        return result
    candidates = []
    fingerprint = hashlib.sha256(sealed).hexdigest()
    identity_rejected = bool(rejected_identity and rejected_identity["session_fingerprint"] == fingerprint)
    if identity_rejected:
        candidates.append(dict(rejected_identity))
    if isinstance(access, dict) and access.get("stage") in (
        "identity",
        "renewal",
        "saved_session",
    ):
        checked = access.get("checked")
        if _display_auth_time(checked) and checked >= verified_at:
            candidates.append(access)
    if renewal and renewal["checked"] >= verified_at:
        candidates.append(
            {
                "checked": renewal["checked"],
                "reason": renewal["reason"],
                "stage": renewal["stage"],
                "http_status": renewal["http_status"],
            }
        )
    if candidates:
        latest = max(candidates, key=lambda event: event["checked"])
        reason, stage = latest.get("reason"), latest.get("stage")
        reason = (
            reason
            if isinstance(reason, str) and reason in AUTH_REASONS
            else "not_confirmed"
        )
        stage = stage if isinstance(stage, str) and stage in AUTH_STAGES else "request"
        status = latest.get("http_status")
        result.update(
            last_checked_at=latest["checked"],
            last_checked=_display_auth_time(latest["checked"]),
            reason=reason,
            stage_code=stage,
            stage=AUTH_STAGES[stage],
            http_status=(
                status if type(status) is int and 100 <= status <= 599 else None
            ),
        )
        if reason not in ("connected", "renewed"):
            result.update(state="attention", message=AUTH_REASONS[reason])
        elif reason == "renewed":
            result.update(
                state="awaiting_verification", message=AUTH_REASONS["renewed"]
            )
    if maintenance.get("session_fingerprint") == fingerprint:
        if maintenance.get("blocked"):
            if result["reason"] == "refresh_rejected" or (
                renewal and renewal["checked"] >= verified_at and renewal["reason"] == "refresh_rejected"
            ):
                result.update(state="reconnect_required", message=AUTH_REASONS["refresh_rejected"])
            else:
                result.update(state="attention", message="Automatic renewal is paused. Check the latest connection result.")
        else:
            retry_at = maintenance.get("retry_at")
            retry_time = _display_auth_time(retry_at)
            if result["state"] == "attention" and retry_time and retry_at > time.time():
                result.update(
                    state="cooldown", retry_at=retry_at, retry_time=retry_time
                )
    if identity_rejected and dict(rejected_identity).get("recovery_pending"):
        result.update(state="recovering", message="Finder is checking the saved sign-in for this account. Listing alerts are paused during recovery.")
    elif identity_rejected:
        result.update(
            state="reconnect_required",
            message="Vinted rejected this account's sign-in. Reconnect the same account in Finder.",
        )
    return result


def proxy_url(value):
    """Validate an owner's explicit fixed proxy, without returning its credentials."""
    if not isinstance(value, str) or not value or len(value) > 2048:
        raise BuyerError("Enter a complete fixed proxy URL, including its port.")
    if any(ord(char) <= 32 or ord(char) == 127 or char in "<>" for char in value):
        raise BuyerError(
            "The proxy URL contains invalid characters. Remove angle brackets, or paste your actual IPRoyal Copy list row."
        )
    if "://" not in value and len(value.split(":")) == 4:
        from vinted_captcha import normalize_proxy

        normalized = normalize_proxy(value)
        if normalized:
            value = normalized
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme not in ("http", "https", "socks5")
            or not parsed.hostname
            or not parsed.port
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
            or (bool(parsed.username) != bool(parsed.password))
        ):
            raise ValueError
    except ValueError:
        raise BuyerError(
            "Paste your actual IPRoyal Copy list row (host:port:username:password), or a complete dedicated proxy URL. Replace example words with your own details."
        ) from None
    return value.rstrip("/")


def network_configuration(*, validate=True, existing_key_only=False):
    with closing(connection()) as conn:
        saved = conn.execute(f"SELECT network FROM {account_table('vinted_buyer')} WHERE id=1").fetchone()
    values = {}
    if saved and saved[0]:
        values = decrypt(saved[0], existing_key_only=True) if existing_key_only else decrypt(saved[0])
    configured_proxy = values.get("proxy") or os.environ.get(
        "VINTED_BUYER_PROXY_URL", ""
    )
    key = values.get("api_key") or os.environ.get("CAPSOLVER_API_KEY", "")
    return {
        "proxy": (
            proxy_url(configured_proxy)
            if configured_proxy and validate
            else configured_proxy
        ),
        "api_key": key,
        "enabled": values.get(
            "enabled",
            os.environ.get("VINTED_CAPSOLVER_ENABLED", "").lower() in ("1", "true"),
        ),
    }


def save_network(form):
    """Store private credentials encrypted; blank fields retain current settings."""
    with exclusive():
        current = network_configuration(validate=False)
        value = form.get("buyer_proxy_url", "").strip()
        key = form.get("buyer_capsolver_key", "").strip()
        if key and not re.fullmatch(r"[A-Za-z0-9_-]{8,256}", key):
            raise BuyerError("The CapSolver API key contains invalid characters.")
        updated = {
            "proxy": (
                proxy_url(value or current["proxy"])
                if value or current["proxy"]
                else ""
            ),
            "api_key": key or current["api_key"],
            "enabled": form.get("buyer_capsolver_enabled") == "yes",
        }
        if updated["enabled"] and not (updated["proxy"] and updated["api_key"]):
            raise BuyerError(
                "Add your dedicated proxy and CapSolver API key before enabling security checks."
            )
        with closing(connection()) as conn, conn:
            conn.execute(
                f"UPDATE {account_table('vinted_buyer')} SET network=?,pending=NULL,enabled=0 WHERE id=1",
                (encrypt(updated),),
            )


def _session_storage_clock():
    """Optional phase evidence cannot interrupt a durable credential save."""
    try:
        return time.perf_counter()
    except Exception:  # noqa: BLE001 -- retain accepted rotations if timing fails
        return None


class Client:
    def __init__(self, saved=None, *, existing_key_only=False):
        self.account_role = current_role()
        self.network = (
            network_configuration(existing_key_only=True) if existing_key_only else network_configuration()
        )
        self.session = BrowserSession()
        self.solver_attempted = False
        self.solver_diagnostics = {}
        self.solver_solved = False
        self._solver_first_kind = None
        self._solver_followup_attempted = False
        self._solver_followup_deadline = 0
        if self.network["proxy"]:
            self.session.proxies.update(
                {"http": self.network["proxy"], "https": self.network["proxy"]}
            )
            self.session.trust_env = False
            self.session.verify = (
                os.environ.get("REQUESTS_CA_BUNDLE")
                or os.environ.get("CURL_CA_BUNDLE")
                or True
            )
        self.session.headers.update(
            {
                **API_HEADERS,
                "Accept": "application/json",
                "Accept-Language": "en-GB",
                "Locale": "en-GB",
                "Origin": BASE,
                "Referer": BASE + "/",
            }
        )
        self.csrf = ""
        self._verified_session = None
        self._purchase_inquiry = False
        self._loaded_session_reference = None
        if saved:
            try:
                self.csrf = saved.get("csrf", "")
                self.restore_cookies(saved)
                self.headers()
            except (AttributeError, TypeError, ValueError) as exc:
                self.session.close()
                logger.warning(
                    "Vinted saved session unavailable: operation=restore error_type=%s",
                    type(exc).__name__,
                )
                raise BuyerError(
                    AUTH_REASONS["saved_session"],
                    reason="saved_session",
                    stage="saved_session",
                ) from None

    def restore_cookies(self, saved):
        records = saved.get("cookie_records")
        if records is None:
            records = [
                {
                    "name": name,
                    "value": value,
                    "domain": "www.vinted.co.uk",
                    "secure": True,
                }
                for name, value in saved.get("cookies", {}).items()
            ]
        if not isinstance(records, list) or len(records) > 200:
            raise ValueError("Invalid cookie records")
        for record in records:
            if not isinstance(record, dict):
                raise TypeError("Invalid cookie record")
            name, value = record.get("name"), record.get("value")
            domain, path = record.get("domain"), record.get("path", "/")
            secure, expires = record.get("secure", True), record.get("expires")
            if (
                not isinstance(name, str)
                or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,256}", name)
                or not isinstance(value, str)
                or len(value) > 16384
                or any(ord(char) < 32 or ord(char) > 126 for char in value)
                or domain not in COOKIE_DOMAINS
                or not isinstance(path, str)
                or not path.startswith("/")
                or len(path) > 2048
                or any(ord(char) <= 32 or ord(char) > 126 for char in path)
                or type(secure) is not bool
                or (
                    expires is not None
                    and (type(expires) is not int or not 0 <= expires <= 253402300799)
                )
            ):
                raise ValueError("Invalid cookie metadata")
            cookie = requests.cookies.create_cookie(
                name, value, domain=domain, path=path, secure=secure, expires=expires
            )
            for flag in (
                "domain_specified",
                "domain_initial_dot",
                "path_specified",
                "discard",
            ):
                if flag in record:
                    if type(record[flag]) is not bool:
                        raise ValueError("Invalid cookie flag")
                    setattr(cookie, flag, record[flag])
            self.session.cookies.set_cookie(cookie)

    def headers(self):
        # The current Vinted web client authenticates with its session cookies.
        # A web cookie is not an independently interchangeable bearer credential.
        self.session.headers.pop("Authorization", None)
        if self.csrf:
            self.session.headers["X-CSRF-Token"] = self.csrf
        else:
            self.session.headers.pop("X-CSRF-Token", None)
        anonymous_id = self.session.cookies.get_dict().get("anon_id")
        if isinstance(anonymous_id, str) and re.fullmatch(
            r"[A-Za-z0-9._~-]{1,256}", anonymous_id
        ):
            self.session.headers["X-Anon-Id"] = anonymous_id
        else:
            self.session.headers.pop("X-Anon-Id", None)

    @timed_operation("security_check")
    def solve_challenge(self, response, data=None, *, allow_checkout_followup=False):
        """Solve once, plus one distinct verification stage at checkout build."""
        if not self.network["enabled"]:
            return False
        from vinted_captcha import extract_challenge, solve_datadome
        from vinted_http import BROWSER_USER_AGENT

        challenge = extract_challenge(response, data)
        if not challenge:
            return False
        from urllib.parse import parse_qs

        parts = urlsplit(challenge)
        marker = parse_qs(parts.query, max_num_fields=64).get("t")
        kind = "captcha" if parts.path.rstrip("/") == "/captcha" else "interstitial"
        options = {}
        if self.solver_attempted:
            remaining = min(10, self._solver_followup_deadline - time.monotonic())
            if not (
                allow_checkout_followup and self.solver_solved
                and self._solver_first_kind in ("captcha", "interstitial")
                and not self._solver_followup_attempted
                and kind != self._solver_first_kind and remaining > 1
                and ((kind == "interstitial" and marker == ["it"])
                     or (kind == "captcha" and marker == ["fe"]))
            ):
                return False
            self._solver_followup_attempted = True
            options["max_seconds"] = remaining
        else:
            self._solver_first_kind = kind if marker == ["fe"] else "interstitial"
            # A second stage may use at most ten seconds, and cannot extend
            # this challenge chain beyond fifteen seconds from its first task.
            self._solver_followup_deadline = time.monotonic() + 15
        self.solver_attempted = True
        self.solver_solved = False
        from vinted_progress import temporary_stage

        with temporary_stage("security_check"):
            result = solve_datadome(
                challenge,
                proxy=self.network["proxy"],
                api_key=self.network["api_key"],
                user_agent=BROWSER_USER_AGENT,
                enabled=True,
                **options,
            )
        public_result = getattr(result, "public", None)
        diagnostics = public_result() if callable(public_result) else None
        self.solver_diagnostics = diagnostics if isinstance(diagnostics, dict) else {}
        logger.info(
            "Vinted security check: state=%s phase=%s code=%s category=%s provider=%s http=%s polls=%s",
            result.state,
            getattr(result, "stage", "") or "none",
            getattr(result, "code", "") or "none",
            getattr(result, "category", "") or "none",
            getattr(result, "provider_error", "") or "none",
            getattr(result, "http_status", None),
            getattr(result, "polls", 0),
        )
        if result.state != "solved":
            return False
        for cookie in list(self.session.cookies):
            if cookie.name == "datadome":
                self.session.cookies.clear(cookie.domain, cookie.path, cookie.name)
        self.session.cookies.set(
            "datadome", result.cookie, domain="www.vinted.co.uk", secure=True
        )
        # Only a previously verified same-account binding authorizes writing.
        # Export full records so all cookie scopes and expiries survive restart;
        # persist_session's CAS rejects a concurrently replaced connection.
        self.persist_session()
        self.solver_solved = True
        return True

    def retry_security_check(self, response, data, error, *, payment=False, allow_checkout_followup=False):
        """Run after rejected-response cookies have been rolled back."""
        if (
            payment
            or response is None
            or error.reason != "security_challenge"
            or response.status_code not in (200, 401, 403, 301, 302, 303, 307, 308)
            or (self.solver_attempted and not allow_checkout_followup)
        ):
            return False
        from vinted_purchase_control import checkpoint

        checkpoint()
        guard = getattr(self, "_reconnect_guard", None)
        if guard is not None:
            # Reconnect cancellation must stop a new paid solver after an
            # already dispatched HTTP read returns a challenge.
            with guard():
                pass
        if not self.solve_challenge(response, data, allow_checkout_followup=allow_checkout_followup):
            return False
        if guard is not None:
            with guard():
                pass
        response.close()
        return True

    def exported(self):
        return {
            "csrf": self.csrf,
            # Retain the legacy view for old callers; restoration uses the full
            # records so domain/path/expiry survive encryption and restarts.
            "cookies": self.session.cookies.get_dict(),
            "cookie_records": [
                {
                    key: getattr(cookie, key)
                    for key in (
                        "name",
                        "value",
                        "domain",
                        "path",
                        "secure",
                        "expires",
                        "domain_specified",
                        "domain_initial_dot",
                        "path_specified",
                        "discard",
                    )
                }
                for cookie in self.session.cookies
            ],
        }

    def log_cookie_evidence(self):
        """Only counts and fixed expiry labels, never cookies, claims or identifiers."""
        prepared = self.session.prepare_request(
            requests.Request("POST", BASE + "/web/api/auth/refresh")
        )
        names = [
            part.split("=", 1)[0].strip()
            for part in prepared.headers.get("Cookie", "").split(";")
        ]
        refresh = [
            cookie
            for cookie in self.session.cookies
            if cookie.name == "refresh_token_web"
        ]
        values = self.session.cookies.get_dict()
        logger.info(
            "Vinted auth cookie evidence: access_sent=%s refresh_sent=%s refresh_stored=%s refresh_expired=%s access_expiry=%s refresh_expiry=%s",
            names.count("access_token_web"),
            names.count("refresh_token_web"),
            len(refresh),
            sum(cookie.is_expired() for cookie in refresh),
            token_expiry_hint(values.get("access_token_web")),
            token_expiry_hint(values.get("refresh_token_web")),
        )

    def bind_verified_session(self, user_id, sealed, saved):
        """Only a same-account identity check may enable session persistence."""
        self._verified_session = (user_id, sealed, saved)

    @timed_operation("session_save")
    @client_account
    def persist_session(self):
        """Keep accepted response rotations without overwriting a newer login."""
        if self._verified_session is None:
            return
        user_id, previous_sealed, previous = self._verified_session
        current = self.exported()
        if current == previous:
            return
        seal_started = _session_storage_clock()
        sealed = encrypt(current)
        sealed_at = _session_storage_clock()
        with closing(connection()) as conn:
            opened_at = _session_storage_clock()
            with conn:
                updated = conn.execute(
                    f"UPDATE {account_table('vinted_buyer')} SET session=? WHERE id=1 AND user_id=? AND session=?",
                    (sealed, user_id, previous_sealed),
                ).rowcount
                if updated:
                    from vinted_session_worker import preserve_renewal_state
                    preserve_renewal_state(
                        conn, previous_sealed, sealed, previous, current,
                        identity_only=getattr(self, "_identity_only_probe", False),
                    )
                written_at = _session_storage_clock()
            committed_at = _session_storage_clock()
        if updated != 1:
            raise BuyerError(
                "The saved Vinted connection changed. Recheck it before buying.",
                reason="saved_session",
                stage="saved_session",
            )
        self._verified_session = (user_id, sealed, current)
        # Numeric storage phases only. Optional evidence must not change an
        # accepted credential save or expose its tokens, SQL, paths or errors.
        try:
            if _session_storage_clock() - seal_started >= 0.1:
                logger.info(
                    "Vinted session storage timing: seal_ms=%.3f write_ms=%.3f commit_ms=%.3f connection_open_ms=%.3f update_ms=%.3f",
                    (sealed_at - seal_started) * 1000,
                    (written_at - sealed_at) * 1000,
                    (committed_at - written_at) * 1000,
                    (opened_at - sealed_at) * 1000,
                    (written_at - opened_at) * 1000,
                )
        except Exception:  # noqa: BLE001 -- diagnostics cannot invalidate rotation
            pass
        logger.info("Vinted verified session rotation: persisted=True")

    @contextmanager
    def accepted_response_cookies(self, stage):
        """Undo requests' automatic cookie merge when a response is rejected.

        An expired identity check may be followed by one normal renewal using
        this same client. Error-response cookies must not replace or delete the
        owner's saved credentials before that renewal. Accepted responses,
        including an explicit two-step login challenge, retain their cookies.
        """
        previous = self.session.cookies.copy()
        try:
            yield
        except Exception:

            def records(cookies, name):
                return {
                    (cookie.domain, cookie.path): (
                        cookie.value,
                        cookie.secure,
                        cookie.expires,
                    )
                    for cookie in cookies
                    if cookie.name == name
                }

            access_changed = records(previous, "access_token_web") != records(
                self.session.cookies, "access_token_web"
            )
            refresh_changed = records(previous, "refresh_token_web") != records(
                self.session.cookies, "refresh_token_web"
            )
            self.session.cookies = previous
            self.headers()
            logger.info(
                "Vinted rejected response cookies: stage=%s access_changed=%s refresh_changed=%s restored=True",
                stage,
                access_changed,
                refresh_changed,
            )
            raise

    def _normalize_security_cookie(self, response, now):
        """Retain one fresh accepted root cookie without guessing its scope."""
        try:
            returned = getattr(response, "cookies", None)
            if not isinstance(returned, requests.cookies.RequestsCookieJar):
                return
            candidates = [cookie for cookie in returned if cookie.name == "datadome"]
            if len(candidates) != 1 or response.status_code not in (200, 201):
                return
            fresh = candidates[0]
            origin = urlsplit(response.url)
            host = (fresh.domain or "").lstrip(".")
            if (
                origin.scheme != "https"
                or origin.hostname not in ("www.vinted.co.uk", "api.vinted.co.uk")
                or origin.port not in (None, 443)
                or origin.username is not None or origin.password is not None
                or fresh.domain not in COOKIE_DOMAINS or fresh.path != "/"
                or fresh.secure is not True
                or any(type(getattr(fresh, flag)) is not bool for flag in (
                    "domain_specified", "domain_initial_dot", "path_specified", "discard"
                ))
                or fresh.port is not None or fresh.port_specified
                or not isinstance(fresh.value, str)
                or not re.fullmatch(r"[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]{16,4096}", fresh.value)
                or (fresh.expires is not None and (
                    type(fresh.expires) is not int or not now < fresh.expires <= 253402300799
                ))
                or (not fresh.domain_specified and fresh.domain.startswith("."))
                or not (origin.hostname == host or (
                    fresh.domain_specified and origin.hostname.endswith("." + host)
                ))
            ):
                return

            def contained(old):
                if (
                    old.name != "datadome" or old.path != fresh.path
                    or old.domain not in COOKIE_DOMAINS or old.secure is not True
                    or type(old.domain_specified) is not bool
                    or (not old.domain_specified and old.domain.startswith("."))
                    or old.port is not None or old.port_specified
                ):
                    return False
                old_host = old.domain.lstrip(".")
                if not fresh.domain_specified:
                    return not old.domain_specified and old_host == host
                return old_host == host or old_host.endswith("." + host)

            # Work on a copy: malformed or ambiguous metadata must not alter an
            # accepted payment result, authentication rotation or original jar.
            normalized = self.session.cookies.copy()
            before = sum(cookie.name == "datadome" for cookie in normalized)
            shadows = 0
            for old in list(normalized):
                same_key = old.name == fresh.name and (old.domain, old.path) == (fresh.domain, fresh.path)
                if same_key or contained(old):
                    shadows += not same_key
                    normalized.clear(old.domain, old.path, old.name)
            normalized.set_cookie(copy(fresh))
            self.session.cookies = normalized
            if shadows:
                logger.info(
                    "Vinted security cookie normalization: received_scope=%s before=%s after=%s shadows_removed=%s",
                    "domain_root" if fresh.domain_specified else "host_only", before,
                    sum(cookie.name == "datadome" for cookie in normalized), shadows,
                )
        except Exception:  # noqa: BLE001,S110 -- never discard an accepted payment
            return

    def update_tokens(self, response, data):
        """Keep accepted token rotations without inventing broader cookie scope."""
        returned = getattr(response, "cookies", None)
        returned = (
            list(returned)
            if isinstance(returned, requests.cookies.RequestsCookieJar)
            else []
        )
        updates = []
        now = time.time()
        for field, cookie in (
            ("access_token", "access_token_web"),
            ("refresh_token", "refresh_token_web"),
        ):
            candidates = [entry for entry in returned if entry.name == cookie]
            # For cookie authentication Set-Cookie is authoritative. An OAuth
            # body can contain a different credential; never overwrite the web
            # cookie with that body value or discard its received scope.
            if len(candidates) > 1:
                raise BuyerError(AUTH_REASONS["unreadable"], reason="unreadable")
            received = candidates[0] if candidates else None
            value = received.value if received is not None else data.get(field)
            if not isinstance(value, str) or not re.fullmatch(
                r"[A-Za-z0-9._~+/=-]{16,8192}", value
            ):
                continue
            if received is not None and (
                (received.domain and received.domain not in COOKIE_DOMAINS)
                or (received.expires is not None and received.expires <= now)
            ):
                continue
            replacement = copy(received) if received is not None and received.domain else None
            if received is None:
                previous = [entry for entry in self.session.cookies if entry.name == cookie]
                if len(previous) > 1:
                    raise BuyerError(
                        "The saved Vinted cookie scope is ambiguous. Reconnect using the original browser cookie records.",
                        reason="saved_session", stage="saved_session",
                    )
                if previous:
                    original = previous[0]
                    if (
                        original.domain not in COOKIE_DOMAINS
                        or not isinstance(original.path, str)
                        or not original.path.startswith("/")
                        or len(original.path) > 2048
                        or any(ord(char) <= 32 or ord(char) > 126 for char in original.path)
                        or any(type(getattr(original, flag)) is not bool for flag in (
                            "secure", "domain_specified", "domain_initial_dot", "path_specified", "discard",
                        ))
                    ):
                        raise BuyerError(
                            AUTH_REASONS["saved_session"], reason="saved_session", stage="saved_session",
                        )
                    replacement = copy(original)
                    replacement.value = value
                    # The body supplies a new credential, not a new destination.
                    # Retain the original domain/path/flags. A persistent cookie
                    # may use a fresh bounded token expiry instead of retaining
                    # the previous credential's stale absolute expiry. Session
                    # cookies stay session-only; maintenance reads their claims.
                    expiry = token_expiry_timestamp(value)
                    if expiry is not None and expiry <= now:
                        continue
                    if original.expires is not None:
                        if expiry is not None:
                            if int(expiry) <= now:
                                continue
                            replacement.expires = int(expiry)
                        elif original.expires <= now:
                            # An opaque replacement supplies no new lifetime.
                            # Do not claim that an already expired cookie became
                            # usable merely because its value changed.
                            continue
            updates.append((cookie, value, replacement))
        # Validate both rotations before mutating either credential. A rejected
        # response also rolls back requests' automatic Set-Cookie merge.
        for cookie, value, replacement in updates:
            # requests can retain both the imported host cookie and a new
            # domain cookie. Sending both lets the old token shadow the new one.
            for saved in list(self.session.cookies):
                if saved.name == cookie:
                    self.session.cookies.clear(saved.domain, saved.path, saved.name)
            if replacement is not None:
                self.session.cookies.set_cookie(replacement)
            else:
                self.session.cookies.set(
                    cookie, value, domain="www.vinted.co.uk", secure=True
                )
        self._normalize_security_cookie(response, now)
        self.headers()
        return any(cookie == "access_token_web" for cookie, _, _ in updates)

    def refresh_security_token(self):
        """Read the current public bootstrap before renewing an expired session.

        The frontend security token changes with web releases. Expired account
        cookies can redirect the homepage into authentication, so read its public
        bootstrap in a separate ordinary session and keep our buyer cookies.
        """
        public = Client()
        # Renewal and its public bootstrap share one paid challenge allowance.
        public.solver_attempted = self.solver_attempted
        try:
            public.homepage()
            previous = self.csrf
            self.csrf = public.csrf
            self.headers()
            logger.info(
                "Vinted renewal bootstrap: csrf_changed=%s", previous != self.csrf
            )
        finally:
            self.solver_attempted = self.solver_attempted or public.solver_attempted
            public.session.close()

    @client_account
    def request(self, method, path, body=None, *, allow_challenge=False, params=None):
        if self.account_role == "seller" and method.upper() not in ("GET", "HEAD") and re.search(r"/(?:purchases|payments|checkout|checkout_build)(?:/|$)", path):
            if not vinted_autobuy.can_submit(self, method.upper(), path):
                raise BuyerError("The selling connection cannot submit a purchase or payment.")
        from vinted_purchase_control import checkpoint

        checkpoint()
        notifications_gateway = path == NOTIFICATIONS_PATH
        orders_gateway = path == ORDER_LIST_PATH
        inquiry_gateway = path == "/messaging/main/inquiries"
        messaging_gateway = inquiry_gateway or path == "/messaging/main/inbox" or bool(re.fullmatch(
            r"/messaging/main/conversations/(?:[0-9]{1,24}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:/replies)?",
            path,
        ))
        pickup_gateway = bool(
            re.fullmatch(
                r"/shipping-estimation/external/shipping_orders/[0-9]{1,24}/nearby_pickup_points",
                path,
            )
        )
        gateway_name = None
        extra = {}
        if notifications_gateway or orders_gateway:
            gateway_name = "orders" if orders_gateway else "notifications"
            fields = {"page", "per_page"}
            if orders_gateway:
                fields.add("type")
            if (
                method != "GET"
                or body is not None
                or allow_challenge
                or not isinstance(params, dict)
                or set(params) != fields
                or type(params["page"]) is not int
                or not 1 <= params["page"] <= 1000
                or type(params["per_page"]) is not int
                or not 1 <= params["per_page"] <= 100
                or (orders_gateway and params["type"] not in ("purchased", "sold"))
            ):
                name = "order list" if orders_gateway else "notifications"
                raise BuyerError(f"Vinted {name} request could not be verified.")
            extra = {
                "params": params,
                "headers": {
                    "Platform": "web",
                    "X-Next-App": "marketplace-web",
                    "Sec-Fetch-Site": "same-site",
                },
            }
        elif messaging_gateway:
            gateway_name = "messages"
            valid_read = method == "GET" and not inquiry_gateway and not path.endswith("/replies") and body is None
            valid_inquiry = (
                inquiry_gateway and method == "POST" and isinstance(body, dict)
                and set(body) == {"item_ids", "receiver_id"}
                and isinstance(body["item_ids"], list) and len(body["item_ids"]) == 1
                and all(isinstance(value, str) and re.fullmatch(r"[0-9]{1,24}", value)
                        for value in [*body["item_ids"], body["receiver_id"]])
            )
            valid_reply = (
                method == "POST" and path.endswith("/replies")
                and isinstance(body, dict)
                and set(body) == {"content", "is_personal_data_sharing_check_skipped", "photo_temp_uuids"}
                and isinstance(body["content"], str) and 0 < len(body["content"]) <= 2000
                and body["is_personal_data_sharing_check_skipped"] is False
                and body["photo_temp_uuids"] is None
            )
            valid_inbox_cursor = (
                path == "/messaging/main/inbox" and valid_read and isinstance(params, dict)
                and set(params) == {"next_cursor"} and isinstance(params["next_cursor"], str)
                and 0 < len(params["next_cursor"]) <= 4096
                and all(ord(c) >= 32 and ord(c) != 127 for c in params["next_cursor"])
            )
            if (params is not None and not valid_inbox_cursor) or allow_challenge or not (valid_read or valid_reply or valid_inquiry):
                raise BuyerError("Vinted conversation request could not be verified.")
            # The current marketplace-web API client uses this public, static
            # CSRF header for messaging (module 243219). It is not the older
            # www session's CSRF value; keep that value for /api/v2 requests.
            extra = {"headers": {"Platform": "web", "X-Next-App": "marketplace-web", "Sec-Fetch-Site": "same-site",
                                 "X-CSRF-Token": "75f6c9fa-dc8e-4e52-a000-e09dd4084b3e"}}
            if valid_inbox_cursor:
                extra["params"] = params
            pending = getattr(self, "_inquiry_read_token", None)
            if valid_read and pending and path == pending[0]:
                extra["headers"]["Read-After-Write-Token"] = pending[1]
                self._inquiry_read_token = None
        elif pickup_gateway:
            gateway_name = "pickup"
            if (
                method != "GET"
                or body is not None
                or allow_challenge
                or not isinstance(params, dict)
                or set(params) != {"country_code", "latitude", "longitude"}
                or params["country_code"] != "GB"
                or any(
                    type(params[key]) not in (int, float)
                    or not math.isfinite(params[key])
                    or not -bound <= params[key] <= bound
                    for key, bound in (("latitude", 90), ("longitude", 180))
                )
            ):
                raise BuyerError("Vinted pickup-point request could not be verified.")
            extra = {
                "params": params,
                "headers": {
                    "Platform": "web",
                    "X-Next-App": "marketplace-web",
                    "Sec-Fetch-Site": "same-site",
                },
            }
        elif params is not None or not path.startswith(("/api/v2/", "/web/api/auth/")):
            raise BuyerError("Unsupported Vinted request.")
        elif method == "POST" and path == "/web/api/auth/refresh" and body is None:
            # Vinted's browser refreshSessionTokens() posts without data.
            # Axios removes Content-Type for this bodyless renewal. Preserve
            # explicitly supplied JSON bodies for other supported callers.
            extra = {"headers": {"Content-Type": None}}
        renewal = path == "/web/api/auth/refresh" or (
            path == "/web/api/auth/oauth"
            and isinstance(body, dict)
            and body.get("grant_type") == "refresh_token"
        )
        stage = (
            "renewal"
            if renewal
            else (
                "sign_in"
                if path.startswith("/web/api/auth/")
                else (
                    "identity"
                    if path == "/api/v2/users/current"
                    else "pickup_points" if pickup_gateway else "request"
                )
            )
        )
        if path.endswith("/payment"):
            referer = BASE + "/checkout?purchase_id=" + path.split("/")[4]
        elif path.startswith("/api/v2/items/"):
            referer = BASE + "/items/" + path.split("/")[4]
        elif renewal or notifications_gateway or messaging_gateway or orders_gateway:
            referer = BASE + "/"
        elif path.startswith("/web/api/auth/"):
            referer = BASE + "/member/login"
        else:
            referer = self.session.headers.get("Referer", BASE + "/")
        self.session.headers["Referer"] = referer
        if gateway_name:
            # Observe cookie scope for this validated API-host request without
            # copying credentials between hosts or changing the actual request.
            # Identity on www does not establish that cookies apply to api.
            api_access_missing = False
            try:
                prepared_pickup = self.session.prepare_request(
                    requests.Request(
                        method,
                        PICKUP_BASE + path,
                        params=extra.get("params"),
                        headers=extra.get("headers"),
                    )
                )
                pickup_cookie_names = [
                    part.split("=", 1)[0].strip()
                    for part in prepared_pickup.headers.get("Cookie", "").split(";")
                ]
                api_access_missing = (
                    bool(self._verified_session)
                    and pickup_cookie_names.count("access_token_web") == 0
                )
                logger.info(
                    "Vinted %s cookie evidence: access_sent=%s refresh_sent=%s csrf_sent=%s",
                    gateway_name,
                    pickup_cookie_names.count("access_token_web"),
                    pickup_cookie_names.count("refresh_token_web"),
                    bool(prepared_pickup.headers.get("X-CSRF-Token")),
                )
            except Exception:  # noqa: BLE001 -- optional evidence cannot stop buying
                logger.info(
                    "Vinted %s cookie evidence: available=False",
                    "pickup" if pickup_gateway else "messages" if messaging_gateway else "notifications",
                )
            if api_access_missing and not pickup_gateway:
                # Keep the offers authentication check. The pickup lookup
                # retains its original request behavior: absent credentials
                # are evidence, not proof that this endpoint will reject it.
                # Never widen cookies; Vinted's response remains authoritative.
                raise BuyerError(
                    AUTH_REASONS["api_cookie_scope"],
                    reason="api_cookie_scope",
                    stage=stage,
                )
        previous_access = self.session.cookies.get_dict().get("access_token_web")
        previous_refresh = self.session.cookies.get_dict().get("refresh_token_web")
        if renewal:
            prepared = self.session.prepare_request(
                requests.Request(
                    method, BASE + path, json=body, headers=extra.get("headers")
                )
            )
            cookie = prepared.headers.get("Cookie", "")
            names = {part.split("=", 1)[0].strip() for part in cookie.split(";")}
            logger.info(
                "Vinted web renewal request: csrf=%s refresh_cookie=%s "
                "access_cookie=%s anon_header=%s bearer=%s json_object=%s bodyless=%s content_type=%s method=%s",
                bool(prepared.headers.get("X-CSRF-Token")),
                "refresh_token_web" in names,
                "access_token_web" in names,
                bool(prepared.headers.get("X-Anon-Id")),
                bool(prepared.headers.get("Authorization")),
                isinstance(body, dict),
                prepared.body is None,
                bool(prepared.headers.get("Content-Type")),
                "oauth" if path == "/web/api/auth/oauth" else "cookie",
            )
        response, data = None, None
        try:
            with self.accepted_response_cookies(stage):
                try:
                    response = self.session.request(
                        method,
                        (PICKUP_BASE if gateway_name else BASE) + path,
                        json=body,
                        timeout=(4, 12),
                        allow_redirects=False,
                        **extra,
                    )
                    log_response_timing(request_operation(method, path, body), response)
                except requests.RequestException:
                    raise BuyerError(
                        AUTH_REASONS["network"], reason="network", stage=stage
                    ) from None
                try:
                    data = response.json()
                except (ValueError, RecursionError):
                    data = None
                if (
                    security_challenge(response, data)
                    or redirect_reason(response) == "security_challenge"
                ):
                    raise response_error(response, data, stage)
                if (
                    allow_challenge
                    and response.status_code == 401
                    and isinstance(data, dict)
                    and isinstance(data.get("payload"), dict)
                    and data["payload"].get("id")
                ):
                    return {"challenge_id": str(data["payload"]["id"])}
                if response.status_code not in (200, 201) or not isinstance(data, dict):
                    raise response_error(response, data, stage)
                if any(
                    data.get(k) for k in ("error", "error_code", "errors")
                ) or data.get("code") not in (
                    None,
                    0,
                ):
                    # Vinted can return a business/authentication error inside HTTP 200.
                    # Never adopt token fields from an explicit error response or let a
                    # nominal status turn that response into an accepted checkout.
                    raise response_error(response, data, stage)
                if stage == "identity":
                    # Requests may already have merged Set-Cookie. Reject an
                    # unusable or different identity while the rollback context
                    # is still active, before adopting or saving any rotation.
                    user = data.get("user") or {}
                    if (
                        not isinstance(user, dict)
                        or not str(user.get("id", "")).isdigit()
                    ):
                        raise BuyerError(
                            "Vinted did not verify the buying account.",
                            stage="identity",
                        )
                    reference = self._verified_session or self._loaded_session_reference
                    if reference is not None and str(user["id"]) != reference[0]:
                        raise BuyerError(
                            AUTH_REASONS["account_changed"],
                            reason="account_changed",
                            stage="identity",
                        )
                access_updated = self.update_tokens(response, data)
                if renewal:
                    # HTTP 200 can still contain an OAuth error or no usable token.
                    # Never treat the imported stale cookie as proof of renewal.
                    if (
                        any(data.get(k) for k in ("error", "error_code"))
                        or not access_updated
                    ):
                        raise response_error(response, data, stage)
                    returned = getattr(response, "cookies", None)
                    cookie_access = (
                        returned.get_dict().get("access_token_web")
                        if isinstance(returned, requests.cookies.RequestsCookieJar)
                        else None
                    )
                    body_access = data.get("access_token")
                    body_refresh = data.get("refresh_token")
                    cookie_refresh = (
                        returned.get_dict().get("refresh_token_web")
                        if isinstance(returned, requests.cookies.RequestsCookieJar)
                        else None
                    )
                    scope = data.get("scope")
                    current_access = self.session.cookies.get_dict().get(
                        "access_token_web"
                    )
                    sources_match = (
                        body_access == cookie_access
                        if isinstance(body_access, str)
                        and isinstance(cookie_access, str)
                        else None
                    )
                    logger.info(
                        "Vinted session renewal: usable_access_token=True "
                        "token_changed=%s body_access=%s cookie_access=%s "
                        "sources_match=%s scope_present=%s scope_user=%s refresh_changed=%s body_refresh=%s cookie_refresh=%s refresh_sources_match=%s refresh_expiry=%s",
                        previous_access != current_access,
                        isinstance(body_access, str),
                        isinstance(cookie_access, str),
                        sources_match,
                        isinstance(scope, str),
                        isinstance(scope, str) and "user" in scope.split(),
                        previous_refresh
                        != self.session.cookies.get_dict().get("refresh_token_web"),
                        isinstance(body_refresh, str),
                        isinstance(cookie_refresh, str),
                        (
                            body_refresh == cookie_refresh
                            if isinstance(body_refresh, str)
                            and isinstance(cookie_refresh, str)
                            else None
                        ),
                        token_expiry_hint(
                            self.session.cookies.get_dict().get("refresh_token_web")
                        ),
                    )
        except BuyerError as error:
            if inquiry_gateway:
                from vinted_offer_inquiries import log_failure
                log_failure(data, error.status)
            # Roll back the entire rejected response before adding a solved
            # security cookie. A payment response never authorizes a replay.
            if error.status == 403 or error.reason == "security_challenge":
                try:
                    from vinted_challenge_diagnostics import log_refusal_evidence

                    log_refusal_evidence(
                        response, data,
                        operation=request_operation(method, path, body),
                        challenged=error.reason == "security_challenge",
                    )
                except Exception:  # noqa: BLE001,S110 -- optional payment evidence
                    pass
            # An owner tap allows only one purchase inquiry. Stop on a
            # challenge even if the response to the write was ambiguous.
            if not (messaging_gateway and self._purchase_inquiry) and self.retry_security_check(
                response, data, error, payment=path.endswith("/payment"),
                allow_checkout_followup=(method == "POST" and path == "/api/v2/purchases/checkout/build"),
            ):
                return self.request(
                    method, path, body, allow_challenge=allow_challenge, params=params
                )
            raise
        if renewal:
            record_auth("renewed", "renewal", response.status_code)
        if stage == "identity":
            self._last_identity_http_status = response.status_code
        if inquiry_gateway and isinstance(data, dict):
            token, conversation_id = data.get("read_after_write_token"), data.get("conversation_id")
            if (isinstance(token, str) and 0 < len(token) <= 8192
                    and all(32 <= ord(char) < 127 for char in token)
                    and isinstance(conversation_id, str)
                    and re.fullmatch(r"(?:[0-9]{1,24}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", conversation_id)):
                self._inquiry_read_token = ("/messaging/main/conversations/" + conversation_id, token)
        self.persist_session()
        return data

    def listing_page(self, url, item_id, *, for_offer=False):
        """Read one canonical listing page with the verified account session."""
        from vinted_gallery import listing_url
        from vinted_page_data import _url_id, parse_offer_item, parse_purchase_item

        target = listing_url(url)
        if not target or _url_id(target) != str(item_id):
            raise BuyerError(
                "The Vinted listing URL could not be verified.",
                reason="item_unavailable",
            )
        navigation = {
            **NAVIGATION_HEADERS,
            "Content-Type": None,
            "Origin": None,
            "Sec-Fetch-Site": "same-origin",
            "Referer": BASE + "/",
        }
        response, data = None, None
        try:
            with self.accepted_response_cookies("request"):
                try:
                    response = self.session.get(
                        target,
                        headers=navigation,
                        timeout=(4, 12),
                        allow_redirects=False,
                    )
                    log_response_timing("listing_page", response)
                    data = homepage_data(response)
                    if not security_challenge(
                        response, data
                    ) and response.status_code in (
                        301,
                        302,
                        307,
                        308,
                    ):
                        location = response.headers.get("Location", "")
                        redirected = urljoin(target, location)
                        canonical = listing_url(redirected)
                        # A single same-origin, same-item slug redirect is normal page
                        # navigation. Never follow sign-in, challenge or foreign URLs.
                        if (
                            canonical
                            and urlsplit(redirected).netloc == "www.vinted.co.uk"
                            and _url_id(canonical) == str(item_id)
                        ):
                            response = self.session.get(
                                canonical,
                                headers=navigation,
                                timeout=(4, 12),
                                allow_redirects=False,
                            )
                            log_response_timing("listing_page", response)
                except requests.RequestException:
                    raise BuyerError(
                        AUTH_REASONS["network"], reason="network"
                    ) from None
                data = homepage_data(response)
                if security_challenge(response, data) or response.status_code != 200:
                    raise response_error(response, data, "request")
                # A successful same-origin response can rotate session cookies even
                # when its item payload is incomplete. Preserve those credentials before
                # parsing; incomplete item metadata still cannot authorize a purchase.
                self.update_tokens(response, {})
        except BuyerError as error:
            if self.retry_security_check(response, data, error):
                return self.listing_page(url, item_id, for_offer=for_offer)
            raise
        token = csrf_from_html(response.text)
        if token:
            self.csrf = token
            self.headers()
        self.persist_session()
        diagnostics = {}
        parse_item = parse_offer_item if for_offer else parse_purchase_item
        item = parse_item(response.text, item_id, diagnostics=diagnostics)
        if item is None:
            logger.info("Vinted listing verification failed: item_id=%s facts=%s",
                        item_id, json.dumps(diagnostics, separators=(",", ":")))
            raise BuyerError(
                "Vinted's current page did not confirm this item's price, seller and availability. No payment was sent.",
                reason="item_unavailable",
            )
        logger.info("Vinted listing page: result=verified http=200 purpose=%s price=%s",
                    "seller_offer" if for_offer else "purchase",
                    "page" if "price" in item else "wardrobe_required")
        return {"item": item}

    def homepage(self):
        navigation = {**NAVIGATION_HEADERS, "Content-Type": None, "Origin": None}
        response, data = None, None
        try:
            with self.accepted_response_cookies("homepage"):
                try:
                    response = self.session.get(
                        BASE + "/",
                        headers=navigation,
                        timeout=(4, 12),
                        allow_redirects=False,
                    )
                    log_response_timing("homepage", response)
                    data = homepage_data(response)
                    if (
                        not security_challenge(response, data)
                        and redirect_reason(response) == "home_redirect"
                    ):
                        # Follow a single canonical homepage redirect on the same HTTPS
                        # origin. Never follow authentication, challenge or other hosts.
                        response = self.session.get(
                            urljoin(BASE, response.headers["Location"]),
                            headers=navigation,
                            timeout=(4, 12),
                            allow_redirects=False,
                        )
                        log_response_timing("homepage", response)
                except requests.RequestException:
                    raise BuyerError(
                        AUTH_REASONS["network"], reason="network", stage="homepage"
                    ) from None
                data = homepage_data(response)
                if security_challenge(response, data) or response.status_code != 200:
                    raise response_error(response, data, "homepage")
                self.update_tokens(response, {})
        except BuyerError as error:
            if self.retry_security_check(response, data, error):
                return self.homepage()
            raise
        token = csrf_from_html(response.text)
        if token:
            self.csrf = token
            self.headers()
            self.persist_session()
            return
        self.persist_session()
        raise BuyerError(
            "Vinted did not supply the security token. The buyer connection has not been verified.",
            reason="csrf",
            stage="homepage",
        )

    def identity(self):
        data = self.request("GET", "/api/v2/users/current")
        user = data.get("user") or {}
        if not isinstance(user, dict) or not str(user.get("id", "")).isdigit():
            raise BuyerError(
                "Vinted did not verify the buying account.", stage="identity"
            )
        return (
            str(user["id"]),
            str(user.get("login") or user.get("username") or user["id"])[:100],
        )


def _reconnect_confirmation(enabled):
    return f"Vinted verified the same buying account. Autobuy is {'on' if enabled else 'off'}."


@client_account
def save_connected(client):
    user_id, username = client.identity()
    with closing(connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        previous = conn.execute(
            f"SELECT user_id,session IS NOT NULL AS saved,verified_at,enabled "
            f"FROM {account_table('vinted_buyer')} WHERE id=1"
        ).fetchone()
        if previous["user_id"] and user_id != previous["user_id"]:
            raise BuyerError(
                AUTH_REASONS["account_changed"],
                reason="account_changed",
                stage="identity",
            )
        saved = client.exported()
        sealed = encrypt(saved)
        reconnecting = (
            (current_role() == "buyer" or vinted_autobuy.selected())
            and previous["user_id"] == user_id
            and previous["saved"] and previous["verified_at"] and separated(conn)
        )
        conn.execute(
            f"UPDATE {account_table('vinted_buyer')} SET session=?,pending=NULL,verified_at=?,user_id=?,username=?,enabled=? WHERE id=1",
            (sealed, time.time(), user_id, username, previous["enabled"] if reconnecting else 0),
        )
    record_auth("connected", "identity", 200)
    from vinted_buyer_events import record_connected

    record_connected((user_id, sealed, saved), manual=True)
    if reconnecting:
        return _reconnect_confirmation(previous["enabled"])
    return None


def reserve_connection_attempt():
    """Shared cooldown for owner-initiated password and existing-session linking."""
    with closing(connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        last = conn.execute(
            f"SELECT login_attempt FROM {account_table('vinted_buyer')} WHERE id=1"
        ).fetchone()[0]
        if time.time() - last < 30:
            raise BuyerError("Wait 30 seconds between connection attempts.")
        conn.execute(
            f"""UPDATE {account_table('vinted_buyer')} SET login_attempt=?,pending=NULL,
            enabled=CASE WHEN ? AND session IS NOT NULL AND user_id IS NOT NULL
                   AND verified_at>0 THEN enabled ELSE 0 END WHERE id=1""",
            (time.time(), (current_role() == "buyer" or vinted_autobuy.selected()) and separated(conn)),
        )


def _browser_connection_fingerprint(sealed, network=None):
    """Server-only revision of the sealed account and its effective connection."""
    network = network_configuration() if network is None else network
    binding = {
        "proxy": network["proxy"],
        "api_key": network["api_key"],
        "enabled": network["enabled"],
        "ca_bundle": os.environ.get("REQUESTS_CA_BUNDLE")
        or os.environ.get("CURL_CA_BUNDLE")
        or "",
    }
    encoded = json.dumps(binding, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(
        b"msj-browser-connection-v1\0"
        + len(sealed).to_bytes(8, "big")
        + sealed
        + encoded
    ).hexdigest()


def browser_session_snapshot():
    """Server-owned binding for reconnecting an already verified buyer."""
    with closing(connection()) as conn:
        row = conn.execute(
            f"SELECT session,user_id,verified_at FROM {account_table('vinted_buyer')} WHERE id=1"
        ).fetchone()
    if (
        not row
        or not isinstance(row[0], bytes)
        or not row[0]
        or not isinstance(row[1], str)
        or not re.fullmatch(r"[0-9]{1,20}", row[1])
        or _display_auth_time(row[2]) is None
    ):
        raise BuyerError(
            "Link your Vinted buyer account first, then use secure browser reconnect.",
            reason="saved_session",
            stage="saved_session",
        )
    return {
        "user_id": row[1],
        "session_fingerprint": _browser_connection_fingerprint(row[0]),
    }


def _browser_auth_cookie_records(cookie_records):
    """Only the two scoped UK authentication cookies may enter this importer."""
    error = BuyerError(
        "Complete your Vinted login in the secure browser before connecting it.",
        reason="not_confirmed",
        stage="saved_session",
    )
    required = {"name", "value", "domain", "path", "secure", "expires"}
    flags = {"domain_specified", "domain_initial_dot", "path_specified", "discard"}
    paths = {
        "access_token_web": "/api/v2/users/current",
        "refresh_token_web": "/web/api/auth/refresh",
    }
    if not isinstance(cookie_records, (list, tuple)) or len(cookie_records) != 2:
        raise error
    normalized, names = [], set()
    now = time.time()
    for record in cookie_records:
        if (
            not isinstance(record, dict)
            or not required <= set(record)
            or set(record) - required - flags
        ):
            raise error
        name, value = record["name"], record["value"]
        domain, path, expires = record["domain"], record["path"], record["expires"]
        if (
            not isinstance(name, str)
            or name not in paths
            or name in names
            or not isinstance(value, str)
            or not re.fullmatch(r"[A-Za-z0-9._~+/=-]{16,8192}", value)
            or not isinstance(domain, str)
            or domain not in COOKIE_DOMAINS
            or not isinstance(path, str)
            or not path.startswith("/")
            or len(path) > 2048
            or any(ord(char) <= 32 or ord(char) > 126 for char in path)
            or record["secure"] is not True
            or (
                expires is not None
                and (
                    type(expires) is not int
                    or not 0 <= expires <= 253402300799
                    or expires <= now
                )
            )
            or any(flag in record and type(record[flag]) is not bool for flag in flags)
            or (
                record.get("domain_specified", True) is False
                and domain != "www.vinted.co.uk"
            )
        ):
            raise error
        request_path = paths[name]
        if not (
            request_path == path
            or (
                request_path.startswith(path)
                and (path.endswith("/") or request_path[len(path) :].startswith("/"))
            )
        ):
            raise error
        names.add(name)
        normalized.append(dict(record))
    return normalized


def replace_browser_session(
    cookie_records,
    *,
    expected_user_id,
    expected_session_fingerprint,
    csrf=None,
    commit_guard=None,
):
    """Verify one same-account browser replacement without renewal or buying changes."""
    if (
        not isinstance(expected_user_id, str)
        or not re.fullmatch(r"[0-9]{1,20}", expected_user_id)
        or not isinstance(expected_session_fingerprint, str)
        or not re.fullmatch(r"[0-9a-f]{64}", expected_session_fingerprint)
    ):
        raise BuyerError(
            "Start a fresh secure browser connection from your dashboard.",
            reason="saved_session",
            stage="saved_session",
        )
    if csrf not in (None, "") and (
        not isinstance(csrf, str)
        or not re.fullmatch(r"[A-Za-z0-9._~+/=-]{16,1024}", csrf)
    ):
        raise BuyerError(
            "Complete your Vinted login in the secure browser before connecting it.",
            reason="not_confirmed",
            stage="saved_session",
        )
    records = _browser_auth_cookie_records(cookie_records)
    client = None
    with exclusive(wait_seconds=45):
        if commit_guard is not None:
            with commit_guard():
                pass
        with closing(connection()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                f"SELECT session,user_id,verified_at,login_attempt FROM {account_table('vinted_buyer')} WHERE id=1"
            ).fetchone()
            if (
                not row
                or not isinstance(row[0], bytes)
                or not row[0]
                or row[1] != expected_user_id
                or _display_auth_time(row[2]) is None
                or _browser_connection_fingerprint(row[0])
                != expected_session_fingerprint
            ):
                raise BuyerError(
                    "The saved account or connection settings changed while the browser login was open. Start a new secure connection.",
                    reason="saved_session",
                    stage="saved_session",
                )
            previous_sealed = row[0]
            now = time.time()
            if now - row[3] < 30:
                raise BuyerError("Wait 30 seconds between connection attempts.")
            # Reserve without clearing the old session, pending code or permission.
            conn.execute(f"UPDATE {account_table('vinted_buyer')} SET login_attempt=? WHERE id=1", (now,))
        try:
            client = Client({"cookie_records": records, "csrf": csrf or ""})
            client._reconnect_guard = commit_guard
            if (
                _browser_connection_fingerprint(previous_sealed, client.network)
                != expected_session_fingerprint
            ):
                raise BuyerError(
                    "The connection settings changed before verification. Start a new secure connection.",
                    reason="saved_session",
                    stage="saved_session",
                )
            if not csrf:
                if commit_guard is not None:
                    with commit_guard():
                        pass
                client.homepage()
            if commit_guard is not None:
                with commit_guard():
                    pass
            user_id, username = client.identity()
            if user_id != expected_user_id:
                raise BuyerError(
                    AUTH_REASONS["account_changed"],
                    reason="account_changed",
                    stage="identity",
                )
            current = client.exported()
            sealed = encrypt(current)
            checked = time.time()
            with (
                commit_guard() if commit_guard is not None else nullcontext(),
                closing(connection()) as conn,
                conn,
            ):
                conn.execute("BEGIN IMMEDIATE")
                if (
                    _browser_connection_fingerprint(previous_sealed)
                    != expected_session_fingerprint
                ):
                    raise BuyerError(
                        "The connection settings changed during verification. Start a new secure connection.",
                        reason="saved_session",
                        stage="saved_session",
                    )
                updated = conn.execute(
                    f"UPDATE {account_table('vinted_buyer')} SET session=?,pending=NULL,verified_at=?,username=? "
                    "WHERE id=1 AND user_id=? AND session=?",
                    (sealed, checked, username, expected_user_id, previous_sealed),
                ).rowcount
                if updated != 1:
                    raise BuyerError(
                        "The saved account changed during verification. Start a new secure connection.",
                        reason="saved_session",
                        stage="saved_session",
                    )
                enabled = conn.execute(
                    f"SELECT enabled FROM {account_table('vinted_buyer')} WHERE id=1"
                ).fetchone()[0]
            # This result records the durable save before optional diagnostics
            # or cleanup. A later bookkeeping failure cannot unverify it.
            result = {
                "outcome": "verified",
                "account_verified": True,
                "same_buyer_account": True,
                "checked_at": checked,
                "autobuy_on": enabled == 1,
                "normal_renewal_verified": False,
                "checkout_created": False,
                "payment_submitted": False,
            }
            # Cookie applicability is observable without an API request. It is
            # not evidence that Vinted will accept notifications or checkout.
            try:
                prepared = client.session.prepare_request(
                    requests.Request("GET", PICKUP_BASE + NOTIFICATIONS_PATH)
                )
                names = [
                    part.split("=", 1)[0].strip()
                    for part in prepared.headers.get("Cookie", "").split(";")
                ]
                result["api_access_cookie_present"] = names.count("access_token_web") == 1
            except Exception:  # noqa: BLE001 -- optional evidence cannot undo the save
                result["api_access_cookie_present"] = None
            try:
                client.bind_verified_session(user_id, sealed, current)
                from vinted_buyer_events import record_connected

                record_connected(client._verified_session, manual=True)
                status = getattr(client, "_last_identity_http_status", None)
                record_auth("connected", "identity", status)
                record_connection_result(
                    "buyer_session", "connected", "identity", status
                )
            except Exception:  # noqa: BLE001 - never log private exception text.
                logger.warning(
                    "Vinted browser reconnect bookkeeping did not complete after verified save."
                )
            return result
        except BuyerError as exc:
            # This new browser attempt is not evidence that the old session failed.
            try:
                record_connection_result(
                    "buyer_session", exc.reason, exc.stage, exc.status
                )
            except Exception:  # noqa: BLE001 - retain the original safe auth result.
                logger.warning(
                    "Vinted browser reconnect failure metadata did not complete."
                )
            raise
        finally:
            if client is not None:
                try:
                    client.session.close()
                except Exception:  # noqa: BLE001 - cleanup cannot reverse saved proof.
                    logger.warning(
                        "Vinted browser reconnect client cleanup did not confirm closure."
                    )


def parse_browser_session_records(raw_json):
    """Parse only an owner's two original scoped authentication cookie records."""
    message = (
        "Paste a JSON array containing only your two original Vinted authentication "
        "cookie records, including their original domain and path."
    )
    if (
        not isinstance(raw_json, str)
        or not raw_json.strip()
        or not raw_json.isascii()
        or len(raw_json) > 32768
    ):
        raise BuyerError(message)

    def unique_fields(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Ambiguous cookie metadata")
            result[key] = value
        return result

    try:
        records = json.loads(raw_json, object_pairs_hook=unique_fields)
        # Orion's phone export can report a dotted Domain together with the
        # opposite host-only flag and no expiry. Reconcile that specific manual
        # export against its explicit Domain; never change the domain or path,
        # manufacture a lifetime, or relax the strict browser-session importer.
        # Vinted still verifies the expected account before replacing a session.
        if isinstance(records, list):
            for record in records:
                if (
                    isinstance(record, dict)
                    and record.get("domain") in (".vinted.co.uk", ".www.vinted.co.uk")
                    and record.get("domain_specified") is False
                    and record.get("domain_initial_dot") is True
                    and "expires" in record
                    and record["expires"] is None
                    and record.get("discard") is False
                ):
                    record["domain_specified"] = True
        return _browser_auth_cookie_records(records)
    except (ValueError, TypeError, RecursionError, OverflowError):
        # Cookie values and parser excerpts must never reach logs or the page.
        raise BuyerError(message) from None


def link_browser_session_records(cookie_records):
    """Reconnect the existing buyer while preserving original browser scope."""
    records = _browser_auth_cookie_records(cookie_records)
    snapshot = browser_session_snapshot()
    result = replace_browser_session(
        records,
        expected_user_id=snapshot["user_id"],
        expected_session_fingerprint=snapshot["session_fingerprint"],
    )
    scope = result.get("api_access_cookie_present")
    applicability = (
        "The saved access cookie applies to Vinted's API host. "
        if scope is True
        else (
            "The saved access cookie does not apply to Vinted's API host; "
            "offers may remain unavailable. Its original scope was preserved. "
            if scope is False
            else "API cookie applicability was not confirmed. "
        )
    )
    return (
        "Vinted verified the same account and saved its connection details. "
        + applicability
        + "Autobuy permission was preserved. This does not verify checkout or payment; "
        "no checkout or payment was created."
    )


def link_session(access_token, refresh_token):
    """Verify an owner's existing credentials; never import anti-bot cookies.

    Connection makes only the normal homepage and account-verification requests.
    No password login, credential renewal or purchase is attempted. A supported
    security check can use one explicitly enabled solver task and one retry.
    Tokens are not persisted unless Vinted confirms the authenticated identity.
    """
    tokens = (access_token.strip(), refresh_token.strip())
    if any(not re.fullmatch(r"[A-Za-z0-9._~+/=-]{16,8192}", v) for v in tokens):
        raise BuyerError(
            "Enter the two session token values from your own UK Vinted account, without cookie names or other text."
        )
    with exclusive():
        reserve_connection_attempt()
        client = Client(
            {"cookies": dict(zip(("access_token_web", "refresh_token_web"), tokens))}
        )
        try:
            client.homepage()
            confirmation = save_connected(client)
            if confirmation:
                return confirmation
            if current_role() == "seller":
                return "Vinted verified the selling account."
            import vinted_session_recovery

            recovered = vinted_session_recovery.recover_linked_client(client)
            if recovered is not None:
                return vinted_session_recovery.summary(recovered)
            return "Vinted verified your existing session. Autobuy is off; review the account and set spending limits before enabling it."
        except BuyerError as exc:
            record_auth(exc.reason, exc.stage, exc.status)
            raise
        finally:
            client.session.close()


def _linked_login_account():
    with closing(connection()) as conn:
        row = conn.execute(f"SELECT user_id,username FROM {account_table('vinted_buyer')} WHERE id=1").fetchone()
    if not row or not all(row):
        raise BuyerError("This account must already be linked in Finder.")
    return row[0], row[1]


def start_login(email, password, *, reconnect=False):
    if (not reconnect and not email) or not password or len(email) > 254 or len(password) > 1024:
        raise BuyerError(
            "Enter your Vinted username or email and password in this form."
        )
    with exclusive():
        if reconnect:
            expected_id, email = _linked_login_account()
        reserve_connection_attempt()
        client = Client()
        if reconnect:
            client.solver_attempted = True
        try:
            client.homepage()
            result = client.request(
                "POST",
                "/web/api/auth/oauth",
                {
                    "client_id": "web",
                    "scope": "user",
                    "grant_type": "password",
                    "username": email,
                    "password": password,
                },
                allow_challenge=True,
            )
            if result.get("challenge_id"):
                pending = dict(
                    client.exported(),
                    challenge_id=result["challenge_id"],
                    expires=time.time() + 600,
                )
                if reconnect:
                    pending["reconnect_user_id"] = expected_id
                with closing(connection()) as conn, conn:
                    conn.execute(
                        f"UPDATE {account_table('vinted_buyer')} SET pending=? WHERE id=1",
                        (encrypt(pending),),
                    )
                record_auth("verification_code", "sign_in", 401)
                return "Vinted sent a sign-in code. Enter it in the verification box below."
            client.homepage()
            return save_connected(client) or "Vinted buyer connected. Choose your spending limits before enabling Autobuy."
        except BuyerError as exc:
            record_auth(exc.reason, exc.stage, exc.status)
            raise
        finally:
            client.session.close()


def check_signin():
    with exclusive():
        with closing(connection()) as conn, conn:
            last = conn.execute(
                f"SELECT last_probe FROM {account_table('vinted_buyer_access')} WHERE id=1"
            ).fetchone()[0]
            if time.time() - last < 300:
                raise BuyerError(
                    "The last connection diagnosis is shown below. Wait five minutes before running it again."
                )
            conn.execute(
                f"UPDATE {account_table('vinted_buyer_access')} SET last_probe=? WHERE id=1", (time.time(),)
            )
        client = Client()
        try:
            client.homepage()
            # A homepage GET cannot establish whether the authentication endpoint
            # accepts this server. Submit one empty request: no account identifier,
            # password, saved buyer session, payment, or alternate network route.
            try:
                client.request(
                    "POST",
                    "/web/api/auth/oauth",
                    {
                        "client_id": "web",
                        "scope": "user",
                        "grant_type": "password",
                        "username": "",
                        "password": "",
                    },
                )
            except BuyerError as exc:
                if exc.status in (400, 401, 422) and exc.reason in (
                    "credentials",
                    "http_error",
                ):
                    record_auth("endpoint_reached", "sign_in", exc.status)
                    return AUTH_REASONS["endpoint_reached"]
                raise
            record_auth("not_confirmed")
            raise BuyerError(
                "The diagnostic returned an unexpected response. No buyer account was connected."
            )
        except BuyerError as exc:
            record_auth(exc.reason, exc.stage, exc.status)
            raise
        finally:
            client.session.close()


def verify_code(code, *, reconnect=False):
    if not re.fullmatch(r"[0-9A-Za-z-]{4,12}", code):
        raise BuyerError("Enter the sign-in code from Vinted.")
    with exclusive():
        with closing(connection()) as conn:
            pending = decrypt(
                conn.execute(f"SELECT pending FROM {account_table('vinted_buyer')} WHERE id=1").fetchone()[
                    0
                ]
            )
        if not pending or pending["expires"] < time.time():
            raise BuyerError("The sign-in attempt expired. Start again.")
        if reconnect and pending.get("reconnect_user_id") != _linked_login_account()[0]:
            raise BuyerError("Start a new sign-in for this account before entering a code.")
        client = Client(pending)
        if reconnect or pending.get("reconnect_user_id"):
            client.solver_attempted = True
        try:
            client.request(
                "POST",
                "/web/api/auth/oauth",
                {
                    "client_id": "web",
                    "scope": "user",
                    "grant_type": "password",
                    "password_type": "two_factor_challenge_code",
                    "control_code": pending["challenge_id"],
                    "verification_code": code,
                    "is_trusted_device": False,
                },
            )
            client.homepage()
            return save_connected(client) or "Vinted buyer connected. Choose your spending limits before enabling Autobuy."
        except BuyerError as exc:
            record_auth(exc.reason, exc.stage, exc.status)
            raise
        finally:
            client.session.close()


@client_account
def renew_saved_client(client):
    """One selected UK renewal; keep accepted rotations before verifying identity.

    The OAuth refresh grant is adapted from Blim's MIT-licensed
    feed/vinted_refresh.py at b4ee651da44c7fe5e387f064d46f77a19541d194.
    Keep MSJ's TLS verification, browser identity, proxy and cross-process lock.
    Never fall through to a second renewal format after an uncertain response.
    """
    method = os.environ.get("VINTED_BUYER_REFRESH_METHOD", "cookie")
    if method not in ("cookie", "oauth"):
        raise BuyerError(
            AUTH_REASONS["renewal_failed"], reason="renewal_failed", stage="renewal"
        )
    path, body = "/web/api/auth/refresh", None
    if method == "oauth":
        refresh = client.session.cookies.get_dict().get("refresh_token_web")
        if not isinstance(refresh, str) or not re.fullmatch(
            r"[A-Za-z0-9._~+/=-]{16,8192}", refresh
        ):
            raise BuyerError(
                AUTH_REASONS["renewal_failed"], reason="renewal_failed", stage="renewal"
            )
        path, body = "/web/api/auth/oauth", {
            "client_id": "web",
            "grant_type": "refresh_token",
            "refresh_token": refresh,
        }
    client.refresh_security_token()
    try:
        if body is None:
            client.request("POST", path)
        else:
            client.request("POST", path, body)
    except BuyerError as renewal:
        if renewal.status in (400, 401, 422) and renewal.reason == "credentials":
            raise BuyerError(
                AUTH_REASONS["refresh_rejected"],
                renewal.status,
                reason="refresh_rejected",
                stage="renewal",
                retry_after=renewal.retry_after,
            ) from None
        if renewal.status in (400, 401, 422) and renewal.reason == "http_error":
            raise BuyerError(
                AUTH_REASONS["renewal_failed"],
                renewal.status,
                reason="renewal_failed",
                stage="renewal",
                retry_after=renewal.retry_after,
            ) from None
        raise
    if client._verified_session is not None:
        # request() already preserves accepted rotations for a bound client.
        # Re-encrypting the same session here would change the DB seal while
        # leaving its compare-and-swap reference stale for the next response.
        client.persist_session()
    else:
        current = client.exported()
        sealed = encrypt(current)
        reference = client._loaded_session_reference
        with closing(connection()) as conn, conn:
            # Preserve an unbound client's accepted rotation even if the
            # subsequent same-account verification fails. Permissions stay put.
            if reference is None:
                conn.execute(f"UPDATE {account_table('vinted_buyer')} SET session=? WHERE id=1", (sealed,))
            else:
                user_id, previous_sealed, _ = reference
                updated = conn.execute(
                    f"UPDATE {account_table('vinted_buyer')} SET session=? WHERE id=1 AND user_id=? AND session=?",
                    (sealed, user_id, previous_sealed),
                ).rowcount
                if updated != 1:
                    raise BuyerError(
                        AUTH_REASONS["saved_session"],
                        reason="saved_session",
                        stage="saved_session",
                    )
        if reference is not None:
            client._loaded_session_reference = (user_id, sealed, current)
    logger.info("Vinted renewed session: csrf_present=%s", bool(client.csrf))
    if not client.csrf:
        client.homepage()


@timed_operation("buyer_connect")
def connected_client(
    *,
    renew_before=0,
    solve_challenges=True,
    allow_refresh=True,
    _renewal_reservation=None,
):
    with closing(connection()) as conn:
        row = conn.execute(
            f"SELECT session,user_id FROM {account_table('vinted_buyer')} WHERE id=1"
        ).fetchone()
    client = None
    renewal_started = False
    deferred_renewal = None
    identity_rejected = False
    try:
        saved = decrypt(row[0])
        if not saved:
            raise BuyerError(
                "Connect your Vinted buyer account in Connections first.",
                reason="saved_session",
                stage="saved_session",
            )
        client = Client(saved)
        client._identity_only_probe = not allow_refresh and not solve_challenges
        # The restored in-memory view is canonical even for legacy flat-cookie
        # saves. Compare response rotations against it, so a refused renewal
        # does not rewrite a session merely to add restoration metadata.
        client._loaded_session_reference = (row[1], row[0], client.exported())
        if not solve_challenges:
            # Status reconciliation must not create a paid solver task or replay
            # a challenged request. The saved network configuration is unchanged.
            client.solver_attempted = True
        client.log_cookie_evidence()
        try:
            user_id, _ = client.identity()
        except BuyerError as exc:
            refresh = saved.get("cookies", {}).get("refresh_token_web")
            expired = exc.status == 401 and exc.reason == "credentials"
            identity_rejected = expired
            if (
                not allow_refresh
                or not (expired or exc.reason == "session_refresh")
                or not refresh
            ):
                raise
            from vinted_session_worker import reserve_renewal

            reserve_renewal(client, reservation=_renewal_reservation)
            renewal_started = True
            renew_saved_client(client)
            user_id, _ = client.identity()
        else:
            if user_id != row[1]:
                raise BuyerError(
                    AUTH_REASONS["account_changed"],
                    reason="account_changed",
                    stage="identity",
                )
            # A verified identity read can rotate credentials before a proactive
            # renewal. Save that accepted rotation now: a later bootstrap or
            # renewal failure must not leave the database with obsolete tokens.
            client.bind_verified_session(*client._loaded_session_reference)
            client.persist_session()
            # A successful identity read may already have rotated the cookies.
            # Claims only schedule renewal; Vinted must verify the same account
            # both before and after any proactive renewal.
            from vinted_session_worker import session_cookie_expiry

            current_session = client.exported()
            current = current_session.get("cookies", {})
            expiry = session_cookie_expiry(current_session, "access_token_web")
            refresh_expiry = session_cookie_expiry(current_session, "refresh_token_web")
            if (
                allow_refresh
                and renew_before
                and user_id == row[1]
                and current.get("refresh_token_web")
                and (
                    (expiry is not None and expiry <= time.time() + renew_before)
                    or (
                        refresh_expiry is not None
                        and refresh_expiry <= time.time() + 2 * 86400
                    )
                )
            ):
                from vinted_session_worker import _ambiguous_renewal_failure, reserve_renewal

                # The identity read may have saved a different encrypted copy of
                # this login. Carry this worker's reservation to that exact copy.
                # Admission still verifies the saved account, deadline and any block.
                verified_seal = client._verified_session[1]
                if (
                    _renewal_reservation
                    and verified_seal != row[0]
                    and _renewal_reservation[0] == hashlib.sha256(row[0]).hexdigest()
                ):
                    _renewal_reservation = (
                        hashlib.sha256(verified_seal).hexdigest(), _renewal_reservation[1]
                    )
                reserve_renewal(client, reservation=_renewal_reservation)
                renewal_started = True
                try:
                    renew_saved_client(client)
                except BuyerError as exc:
                    # The same account was verified in this maintenance cycle.
                    # An unexplained proactive refusal can wait while access is valid.
                    if (
                        _renewal_reservation is None
                        or not separated()
                        or not _ambiguous_renewal_failure(exc)
                        or (expiry is not None and expiry <= time.time())
                    ):
                        raise
                    deferred_renewal = exc
                else:
                    user_id, _ = client.identity()
        if user_id != row[1]:
            raise BuyerError(
                AUTH_REASONS["account_changed"],
                reason="account_changed",
                stage="identity",
            )
        if client._verified_session is None:
            # Expired-session recovery keeps accepted renewal credentials before
            # its identity read. Bind their CAS reference only after Vinted has
            # verified the original buyer, then save any identity rotation too.
            client.bind_verified_session(*client._loaded_session_reference)
            client.persist_session()
        saved = client.exported()
        _, previous_sealed, previous_saved = client._verified_session
        # A fresh identity confirmation must not make an unchanged session look
        # like a replacement login. Maintenance binds its cooldown to the seal;
        # retain that seal when accepted response persistence already saved this
        # exact payload, while still compare-and-swapping the verification time.
        sealed = previous_sealed if saved == previous_saved else encrypt(saved)
        with closing(connection()) as conn, conn:
            updated = conn.execute(
                f"UPDATE {account_table('vinted_buyer')} SET session=?,verified_at=? WHERE id=1 AND user_id=? AND session=?",
                (sealed, time.time(), user_id, previous_sealed),
            ).rowcount
        if updated != 1:
            raise BuyerError(
                AUTH_REASONS["saved_session"],
                reason="saved_session",
                stage="saved_session",
            )
        client.bind_verified_session(user_id, sealed, saved)
        if renewal_started:
            from vinted_session_worker import record_renewal_result

            record_renewal_result(
                deferred_renewal, session_fingerprint=hashlib.sha256(sealed).hexdigest()
            )
            if deferred_renewal is not None:
                record_auth(deferred_renewal.reason, deferred_renewal.stage, deferred_renewal.status)
                client.deferred_renewal = deferred_renewal
        record_auth("connected", "identity", 200)
        from vinted_buyer_events import record_connected

        record_connected(client._verified_session)
        vinted_autobuy.bind_client(client, user_id)
        return client
    except BuyerError as exc:
        # A bounded recovery must refer to the exact session used by this
        # failed client. Never adopt a newer connection which replaced it while
        # the rejected request was in flight.
        failure_checked_at = time.time()
        exc.identity_rejected = identity_rejected
        exc.session_fingerprint = None
        reference = (
            client._verified_session or client._loaded_session_reference
            if client
            else None
        )
        if reference is not None:
            expected_user, expected_sealed, _ = reference
            try:
                with closing(connection()) as conn:
                    current = conn.execute(
                        f"SELECT session,user_id FROM {account_table('vinted_buyer')} WHERE id=1"
                    ).fetchone()
                    if (current and current[0] == expected_sealed and current[1] == expected_user):
                        from vinted_session_worker import (
                            _ambiguous_renewal_failure,
                            can_renew_saved_access,
                            first_recovery_retry,
                        )
                        exc.session_fingerprint = hashlib.sha256(expected_sealed).hexdigest()
                        exc.access_probe_only = not allow_refresh and identity_rejected
                        ambiguous = _ambiguous_renewal_failure(exc)
                        temporary = exc.reason in {"network", "rate_limited"} or (
                            type(exc.status) is int and exc.status >= 500
                        )
                        exc.awaiting_saved_renewal = bool(
                            identity_rejected and (exc.access_probe_only or temporary or ambiguous)
                            and can_renew_saved_access(
                                conn, saved, exc.session_fingerprint, failure_checked_at,
                                ambiguous=ambiguous and not exc.retry_after,
                            )
                        )
                        exc.first_recovery_retry = exc.awaiting_saved_renewal and first_recovery_retry(
                            conn, exc, exc.session_fingerprint, failure_checked_at
                        )
            except (sqlite3.Error, OSError):
                # Optional recovery metadata must not obscure the auth failure.
                pass
        if renewal_started and exc.reason != "cancelled":
            from vinted_session_worker import record_renewal_result

            record_renewal_result(exc, session_fingerprint=exc.session_fingerprint)
        # A local backoff decision is not a new Vinted refusal. Keep the
        # original upstream reason/status and notice incident unchanged.
        if exc.reason not in ("renewal_cooldown", "renewal_blocked", "cancelled"):
            record_auth(exc.reason, exc.stage, exc.status)
            from vinted_connection_notices import record_failure

            record_failure(exc, exc.session_fingerprint, checked_at=failure_checked_at)
        if client:
            client.session.close()
        raise


def check_saved_connection(*, solve_challenges=True):
    """Owner-requested identity check; never creates a checkout or payment."""
    with exclusive():
        with closing(connection()) as conn, conn:
            last = conn.execute(
                f"SELECT last_probe FROM {account_table('vinted_buyer_access')} WHERE id=1"
            ).fetchone()[0]
            if time.time() - last < 30:
                raise BuyerError(
                    "Wait 30 seconds before checking this connection again."
                )
            conn.execute(
                f"UPDATE {account_table('vinted_buyer_access')} SET last_probe=? WHERE id=1", (time.time(),)
            )
        client = connected_client() if solve_challenges else connected_client(solve_challenges=False)
        client.session.close()
    return (
        "Vinted verified your saved buyer session. No checkout or payment was created."
    )


def save_limits(form):
    if "buyer_max_total" in form or "buyer_max_extra" in form:
        raise BuyerError(
            "Budgets are now set on each search. Reload Connections before enabling Autobuy."
        )
    try:
        info = json.loads(form.get("buyer_browser_info", "{}"))
        if not isinstance(info, dict):
            raise TypeError
        browser_info = {
            key: info[key]
            for key in (
                "color_depth",
                "java_enabled",
                "language",
                "screen_height",
                "screen_width",
                "timezone_offset",
            )
        }
        if not all(
            isinstance(browser_info[k], int) and 0 < browser_info[k] <= 20000
            for k in ("screen_height", "screen_width", "color_depth")
        ):
            raise ValueError
        if (
            not isinstance(browser_info["java_enabled"], bool)
            or not isinstance(browser_info["language"], str)
            or len(browser_info["language"]) > 35
            or not isinstance(browser_info["timezone_offset"], int)
            or abs(browser_info["timezone_offset"]) > 900
        ):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        raise BuyerError(
            "Reload this page to capture your device details, then save the buyer settings again."
        ) from None
    current = settings()
    pickup_mode = form.get("buyer_pickup_mode", current["pickup_mode"])
    preferred_card = form.get(
        "buyer_card_last4", current["preferred_card_last4"]
    ).strip()
    if pickup_mode not in ("saved", "nearest") or (
        preferred_card and not re.fullmatch(r"[0-9]{4}", preferred_card)
    ):
        raise BuyerError(
            "Choose a pickup preference and enter only the four ending digits of your saved card."
        )
    enabled = form.get("buyer_enabled") == "yes"
    if enabled and not current["connected"]:
        raise BuyerError("Connect your Vinted buyer account first.")
    # Let background reads yield before this brief owner settings write.
    # Keep the normal bounded lock and leave all fields untouched on timeout.
    with exclusive(wait_seconds=5), closing(connection()) as conn, conn:
        conn.execute(
            f"UPDATE {account_table('vinted_buyer')} SET browser_info=?,enabled=?,pickup_mode=?,preferred_card_last4=? WHERE id=1",
            (json.dumps(browser_info), enabled, pickup_mode, preferred_card),
        )


def disconnect():
    with exclusive(), closing(connection()) as conn, conn:
        conn.execute(
            f"UPDATE {account_table('vinted_buyer')} SET session=NULL,pending=NULL,verified_at=NULL,user_id=NULL,username=NULL,enabled=0 WHERE id=1"
        )
        conn.execute(f"DELETE FROM {account_table('vinted_buyer_event')}")



def connect_separate_buyer(expected_username, *, cookie_records=None, access_token="", refresh_token=""):
    """Verify a new buyer with the existing client and atomically preserve selling."""
    if current_role() != "buyer":
        raise BuyerError("Choose the separate buying connection.")
    expected_username = expected_username.strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", expected_username):
        raise BuyerError("Enter the exact Vinted username of your new buying account.")
    if cookie_records is not None:
        saved = {"cookie_records": _browser_auth_cookie_records(cookie_records)}
    else:
        tokens = (access_token.strip(), refresh_token.strip())
        if any(not re.fullmatch(r"[A-Za-z0-9._~+/=-]{16,8192}", value) for value in tokens):
            raise BuyerError("Enter the new buying account's two session values privately.")
        saved = {"cookies": dict(zip(("access_token_web", "refresh_token_web"), tokens))}
    client = None
    with exclusive(wait_seconds=5):
        with closing(connection()) as conn, conn:
            previous = conn.execute("SELECT user_id,session,verified_at,login_attempt FROM vinted_buyer WHERE id=1").fetchone()
            if not previous or not all(previous[:3]):
                raise BuyerError("Keep your existing selling account connected before adding a separate buyer.")
            if time.time() - previous[3] < 30:
                raise BuyerError("Wait 30 seconds between connection attempts.")
            if conn.execute("SELECT 1 FROM vinted_buy_attempts WHERE state IN ('paying','unknown','needs_action') LIMIT 1").fetchone():
                raise BuyerError("Resolve the existing unconfirmed payment before changing the buying account. No account was changed.")
            conn.execute("UPDATE vinted_buyer SET login_attempt=? WHERE id=1", (time.time(),))
        try:
            client = Client(saved)
            client.homepage()
            user_id, username = client.identity()
            if username.casefold() != expected_username.casefold():
                raise BuyerError("Vinted verified a different username from the new buying account you entered. Both saved accounts were kept.", reason="account_changed", stage="identity")
            exported = client.exported()
            sealed = encrypt(exported)
            from vinted_accounts import preserve_seller
            with closing(connection()) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                current = conn.execute("SELECT user_id,session,enabled FROM vinted_buyer WHERE id=1").fetchone()
                if current is None or current[:2] != previous[:2]:
                    raise BuyerError("The saved connection changed. Check it before changing the buyer.", reason="saved_session", stage="saved_session")
                seller_id = preserve_seller(conn)
                if user_id == seller_id:
                    raise BuyerError("This is your selling account. Sign into the different account you want to use for buying.", reason="account_changed", stage="identity")
                same_buyer = user_id == current["user_id"]
                conn.execute(
                    "UPDATE vinted_buyer SET session=?,pending=NULL,verified_at=?,user_id=?,username=? WHERE id=1",
                    (sealed, time.time(), user_id, username),
                )
                if not same_buyer:
                    conn.execute("UPDATE vinted_buyer SET enabled=0,preferred_card_last4='',browser_info='{}' WHERE id=1")
                conn.execute("UPDATE vinted_buyer_maintenance SET session_fingerprint=NULL,retry_at=0,blocked=0 WHERE id=1")
            logger.info("Vinted separate accounts: buyer_verified=True seller_preserved=True autobuy_enabled=%s; no checkout or payment",
                        bool(same_buyer and current["enabled"]))
            record_auth("connected", "identity", 200)
            record_connection_result("buyer_session", "connected", "identity", 200)
            from vinted_buyer_events import record_connected
            record_connected((user_id, sealed, exported), manual=True)
            if same_buyer:
                return _reconnect_confirmation(current["enabled"])
            return "New buying account verified and connected. Your original account remains connected for offers and messages. Autobuy is off; review the new account's payment choice and buying settings before enabling it."
        finally:
            if client is not None:
                client.session.close()
