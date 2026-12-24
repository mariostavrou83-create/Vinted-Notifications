"""Native inquiry bridge to MSJ's private disposable browser container."""
import logging
import math
import os
import requests

logger = logging.getLogger(__name__)
NAMES = {"access_token_web", "refresh_token_web", "anon_id", "csrf_token"}
DOMAINS = {".vinted.co.uk", "vinted.co.uk", "www.vinted.co.uk", ".www.vinted.co.uk", "api.vinted.co.uk"}
BASE = "http://msj-offer-browser.railway.internal:8080"


def enabled():
    return os.environ.get("MSJ_OFFERS_NATIVE_INQUIRIES") == "1"


def call(path, payload=None):
    token = os.environ.get("MSJ_BROWSER_TOKEN", "")
    if len(token) < 32 or path not in ("/preflight", "/inquiry"):
        raise ValueError("Private browser is not configured")
    with requests.Session() as session:
        session.trust_env = False
        response = session.post(BASE + path, json=payload,
                                headers={"Authorization": "Bearer " + token},
                                timeout=(5, 60), allow_redirects=False)
        if response.status_code != 200 or len(response.content) > 65536:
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
                or c.get("secure") is not True or not isinstance(c.get("value"), str)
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


def create(client, job):
    from vinted_buyer import BuyerError
    from vinted_offer_inquiries import conversation_id
    from vinted_reconnect_browser import _proxy_settings
    if not client._verified_session or client._verified_session[0] != job["account_id"]:
        raise BuyerError("The selling account changed", reason="account_changed")
    cookies = [c for c in client.exported()["cookie_records"] if c["name"] in NAMES and c["domain"] in DOMAINS]
    try:
        result = call("/inquiry", {"item_id": job["item_id"], "recipient_id": job["recipient_id"],
                                  "account_id": job["account_id"], "cookies": cookies,
                                  "proxy": _proxy_settings(client.network["proxy"])})
        cid = conversation_id(result.get("conversation_id"))
        records = returned_records(result.get("cookies"))
        if not cid:
            raise ValueError("Conversation not confirmed")
    except Exception:
        logger.info("Vinted native inquiry was not confirmed: queue_id=%s", job["id"])
        raise BuyerError("The native Vinted conversation needs checking", 403, reason="forbidden") from None
    # Restore only scoped cookies from our own browser. The identity request
    # must still verify this same account before any rotation is saved.
    with client.accepted_response_cookies("identity"):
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
