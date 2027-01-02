"""Native inquiry bridge to MSJ's private disposable browser container."""
import logging
from contextlib import contextmanager
from dataclasses import dataclass
import math
import os
import time
import requests

logger = logging.getLogger(__name__)
NAMES = {"access_token_web", "refresh_token_web", "anon_id", "csrf_token", "datadome"}
DOMAINS = {".vinted.co.uk", "vinted.co.uk", "www.vinted.co.uk", ".www.vinted.co.uk", "api.vinted.co.uk"}
BASE = "http://msj-offer-browser.railway.internal:8080"
READINESS_SECONDS = 30
_UNPREPARED = object()


@dataclass(frozen=True)
class WorkerReadiness:
    """Private service health only; contains no account or browser state."""
    checked_at: float
    preparation_id: str | None = None


@contextmanager
def measured(stage):
    started = time.monotonic()
    outcome = "error"
    try:
        yield
        outcome = "ok"
    finally:
        try:
            logger.info("Vinted inquiry timing: stage=%s seconds=%.3f outcome=%s",
                        stage, time.monotonic()-started, outcome)
        except Exception:
            pass  # Diagnostics cannot change a confirmed or refused action.



class WorkerUnavailable(Exception):
    """No inquiry was submitted because the private worker was not ready."""


class ConversationTimeout(Exception):
    """The browser timed out opening this chat. The inquiry must not be replayed."""


class VintedRefused(Exception):
    pass


class InquiryPostRefused(VintedRefused):
    pass


def await_worker(session):
    # Railway may need to wake this private service. Only the read-only health
    # request is retried; the conversation POST is submitted at most once.
    for attempt in range(3):
        try:
            response = session.get(BASE + "/health", timeout=(5, 5), allow_redirects=False)
            if response.status_code == 200 and response.json().get("ready") is True:
                return
        except (requests.RequestException, ValueError, AttributeError):
            pass
        if attempt < 2:
            time.sleep(1)
    raise WorkerUnavailable()


def prepare_worker():
    """Prepare one blank, disposable Chromium before taking an account lock.

    Only the broker token is sent. Account cookies, proxy credentials and
    marketplace URLs are attached later, after acquiring the account lock.
    Older workers retain health-only readiness during a rolling deployment.
    """
    token = os.environ.get("MSJ_BROWSER_TOKEN", "")
    if len(token) < 32:
        raise WorkerUnavailable()
    with measured("worker_prepare_outside_lock"), requests.Session() as session:
        session.trust_env = False
        await_worker(session)
        try:
            response = session.post(BASE + "/prepare", headers={"Authorization": "Bearer " + token},
                                    timeout=(5, 40), allow_redirects=False)
            if response.status_code == 404:
                return WorkerReadiness(time.monotonic())
            if response.status_code != 200 or len(response.content) > 1024:
                raise WorkerUnavailable()
            result = response.json()
            marker = result.get("preparation_id")
            if (result.get("ready") is not True or not isinstance(marker, str)
                    or not 20 <= len(marker) <= 100 or not marker.isascii()):
                raise WorkerUnavailable()
        except (requests.RequestException, ValueError, AttributeError):
            # No account data or inquiry was supplied, so startup is safe to defer.
            raise WorkerUnavailable() from None
    return WorkerReadiness(time.monotonic(), marker)


def enabled():
    return os.environ.get("MSJ_OFFERS_NATIVE_INQUIRIES") == "1"


def call(path, payload=None, *, readiness=_UNPREPARED):
    token = os.environ.get("MSJ_BROWSER_TOKEN", "")
    if len(token) < 32 or path not in ("/preflight", "/inquiry"):
        raise ValueError("Private browser is not configured")
    with requests.Session() as session:
        session.trust_env = False
        if readiness is _UNPREPARED:
            # Keep the standalone/preflight contract. OfferWorker always passes
            # an explicit marker (or None), so it never waits for health here.
            with measured("worker_health_inline"):
                await_worker(session)
        elif (not isinstance(readiness, WorkerReadiness)
                or not 0 <= time.monotonic()-readiness.checked_at <= READINESS_SECONDS):
            raise WorkerUnavailable()
        headers = {"Authorization": "Bearer " + token}
        if isinstance(readiness, WorkerReadiness) and readiness.preparation_id:
            headers["X-MSJ-Preparation"] = readiness.preparation_id
        with measured("private_" + path.strip("/")):
            response = session.post(BASE + path, json=payload,
                                    headers=headers,
                                    timeout=(5, 100), allow_redirects=False)
        if response.status_code != 200 or len(response.content) > 65536:
            logger.info("Private inquiry worker response: http=%s", response.status_code)
            if (path == "/inquiry" and response.status_code == 408 and len(response.content) < 1024
                    and "Retry-After" not in response.headers
                    and response.json() == {"error": "conversation_timeout"}):
                raise ConversationTimeout()
            if response.status_code == 403 and len(response.content) < 1024:
                if (path == "/inquiry" and response.json() ==
                        {"error": "vinted_refused", "stage": "inquiry_post"}):
                    raise InquiryPostRefused()
                raise VintedRefused()
            if (path == "/inquiry" and response.status_code == 503 and len(response.content) < 1024
                    and response.json() == {"error": "browser_not_started"}):
                # Only the private worker can establish that no inquiry began.
                raise WorkerUnavailable()
            raise ValueError("Private browser did not confirm the action")
        return response.json()


def preflight():
    if not enabled():
        return
    try:
        ready = call("/preflight").get("ready") is True
    except Exception:
        ready = False
    logger.info("Vinted native inquiry browser preflight: ready=%s", ready)


def returned_records(cookies):
    if not isinstance(cookies, list) or not 1 <= len(cookies) <= 20:
        raise ValueError("Cookie records could not be verified")
    records = []
    for c in cookies:
        if (not isinstance(c, dict) or c.get("name") not in NAMES or c.get("domain") not in DOMAINS
                or type(c.get("secure")) is not bool
                or (c.get("name") in ("access_token_web", "refresh_token_web") and c["secure"] is not True)
                or not isinstance(c.get("value"), str)
                or not 1 <= len(c["value"]) <= 16384
                or not isinstance(c.get("path"), str) or not c["path"].startswith("/")):
            raise ValueError("Cookie scope could not be verified")
        expiry = c.get("expires", -1)
        if type(expiry) not in (float, int) or not math.isfinite(expiry) or (expiry != -1 and expiry <= 0):
            raise ValueError("Cookie expiry could not be verified")
        records.append({"name": c["name"], "value": c["value"], "domain": c["domain"],
                        "path": c["path"], "secure": True, "expires": None if expiry == -1 else int(expiry),
                        "domain_specified": c["domain"].startswith("."),
                        "domain_initial_dot": c["domain"].startswith("."),
                        "path_specified": True, "discard": expiry == -1})
    if not any(c["name"] == "access_token_web" for c in records):
        raise ValueError("Missing access cookie")
    return records


def create(client, job, *, readiness=_UNPREPARED):
    from vinted_buyer import BuyerError
    from vinted_offer_inquiries import conversation_id
    from vinted_reconnect_browser import _proxy_settings
    if not client._verified_session or client._verified_session[0] != job["account_id"]:
        raise BuyerError("The selling account changed", reason="account_changed")
    cookies = [c for c in client.exported()["cookie_records"] if c["name"] in NAMES and c["domain"] in DOMAINS]
    try:
        result = call("/inquiry", {"item_id": job["item_id"], "recipient_id": job["recipient_id"],
                                  "account_id": job["account_id"], "cookies": cookies,
                                  "proxy": _proxy_settings(client.network["proxy"])}, readiness=readiness)
        cid = conversation_id(result.get("conversation_id"))
        records = returned_records(result.get("cookies"))
        if not cid:
            raise ValueError("Conversation not confirmed")
    except ConversationTimeout:
        raise BuyerError("The chat timed out", reason="chat_timeout", stage="conversation") from None
    except WorkerUnavailable:
        raise BuyerError("The private browser is waking up", 503, reason="network", stage="browser_start") from None
    except InquiryPostRefused:
        raise BuyerError("Vinted declined this inquiry", 403, reason="forbidden", stage="inquiry_post") from None
    except VintedRefused:
        raise BuyerError("Vinted refused the cloud browser", 403, reason="forbidden") from None
    except Exception as exc:
        logger.info("Vinted native inquiry was not confirmed: queue_id=%s error_type=%s", job["id"], type(exc).__name__)
        raise BuyerError("The native Vinted conversation needs checking", reason="browser_unconfirmed") from None
    # Restore only scoped cookies from our own browser. The identity request
    # must still verify this same account before any rotation is saved.
    with measured("returned_cookie_identity"), client.accepted_response_cookies("identity"):
        for c in list(client.session.cookies):
            if c.name in NAMES and c.domain in DOMAINS:
                client.session.cookies.clear(c.domain, c.path, c.name)
        client.restore_cookies({"cookie_records": records})
        client.headers()
        user_id, _ = client.identity()
        if user_id != job["account_id"]:
            raise BuyerError("The selling account changed", reason="account_changed")
    logger.info("Vinted native inquiry confirmed: queue_id=%s", job["id"])
    return {"conversation_id": cid}
