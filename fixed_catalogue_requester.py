"""One fixed anonymous UK catalogue transport; no account or fallback transport."""

import json
import logging
import math
import time
from urllib.parse import urlsplit

import httpx
import requests
from requests.exceptions import ConnectionError, HTTPError, ProxyError, Timeout

from polling import budget, retry_after_seconds

ORIGIN = "https://www.vinted.co.uk/"
CATALOGUE = "https://api.vinted.co.uk/svc-catalogue/items"
MAX_BYTES = 2 * 1024 * 1024
logger = logging.getLogger(__name__)


def validate_fixed_proxy(value):
    """Reject malformed private configuration without including it in errors."""
    try:
        if not isinstance(value, str) or any(c.isspace() for c in value):
            raise ValueError
        parsed = urlsplit(value)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or not parsed.port or not 1 <= parsed.port <= 65535
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError("A fixed HTTP proxy URL with a port is required") from None
    return value


def restricted_body(body):
    """Detect only explicit refusal evidence; never solve or follow challenges."""
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        data = {}
    if isinstance(data, dict):
        code = data.get("message_code", data.get("error_code", ""))
        if isinstance(code, str) and code in {
            "captcha_required", "verification_required", "security_challenge",
            "account_blocked", "account_restricted", "user_blocked",
        }:
            return True
    return any(marker in body[:65536].lower() for marker in (
        b"captcha-delivery.com", b"cf-chl-", b"g-recaptcha",
    ))


class FixedGuestSessionUnavailable(RuntimeError):
    pass


class FixedGuestRequester:
    """Items-compatible requester, owned by one route worker for its lifetime."""

    def __init__(self, fixed_proxy, *, client_factory=None, private_budget=None):
        proxy = validate_fixed_proxy(fixed_proxy)
        self.locale = "www.vinted.co.uk"
        self.request_deadline = None
        # Only the startup proxy check passes its own, so a bad new proxy cannot
        # pause the working ones.
        self.private_budget = private_budget
        try:
            self.session = (client_factory or httpx.Client)(
                proxy=proxy, follow_redirects=False, trust_env=False,
                limits=httpx.Limits(max_connections=8, max_keepalive_connections=8),
                timeout=httpx.Timeout(5, connect=2, pool=1),
                # UK wording needs an English request; no language was sent before.
                headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en-GB,en;q=0.9"},
            )
        except (ValueError, httpx.InvalidURL):
            raise ValueError("Fixed catalogue transport configuration failed") from None

    @property
    def _budget(self):
        return self.private_budget or budget

    def set_locale(self, locale):
        if locale not in ("www.vinted.co.uk", "vinted.co.uk"):
            raise ValueError("Fixed catalogue routes support the UK market only")

    def get_api_host(self):
        return "api.vinted.co.uk"

    def close(self):
        self.session.close()

    @staticmethod
    def _response(status, headers, body, url):
        response = requests.Response()
        response.status_code = status
        response.headers.update(headers)
        response._content = body
        response._content_consumed = True
        response.url = url  # Fixed public endpoint only; never a proxy or search URL.
        return response

    def _refuse(self, response, reason):
        self.session.cookies.clear()
        self._budget.pause_auth_refusal(max(60, retry_after_seconds(response.headers.get("Retry-After"))))
        logger.warning("Fixed catalogue refused: status=%s reason=%s", response.status_code, reason)
        raise HTTPError("Fixed catalogue access refused", response=response)

    def _request(self, method, url, *, params=None, headers=None):
        self._budget.check()
        seconds = 5.0
        if self.request_deadline is not None:
            if not isinstance(self.request_deadline, (int, float)) or not math.isfinite(self.request_deadline):
                raise ValueError("Invalid catalogue deadline")
            seconds = max(.001, min(seconds, self.request_deadline))
        started = time.monotonic()
        try:
            with self.session.stream(
                method, url, params=params, headers=headers,
                timeout=httpx.Timeout(seconds, connect=min(2, seconds), pool=min(1, seconds)),
            ) as incoming:
                response = self._response(incoming.status_code, incoming.headers, b"", url)
                status = incoming.status_code
                if status in (401, 403) or 300 <= status < 400:
                    self._refuse(response, "status")
                if status == 407:
                    raise HTTPError("Assigned proxy authentication failed", response=response)
                if status == 429 or status >= 500:
                    delay = max(60, retry_after_seconds(incoming.headers.get("Retry-After")))
                    self._budget.pause(delay, rate_limited=status == 429)
                    raise HTTPError("Catalogue provider requested a wait", response=response)
                if status != 200:
                    self._refuse(response, "unexpected_status")
                if time.monotonic() - started >= seconds:
                    raise httpx.ReadTimeout("Catalogue request deadline")
                body = bytearray()
                for chunk in incoming.iter_bytes(chunk_size=65536):
                    if time.monotonic() - started >= seconds:
                        raise httpx.ReadTimeout("Catalogue request deadline")
                    body.extend(chunk)
                    if len(body) > MAX_BYTES:
                        self._budget.pause(60)
                        raise ValueError("Catalogue response exceeded the size limit")
                response._content = bytes(body)
                if restricted_body(response.content):
                    self._refuse(response, "explicit_restriction")
                return response
        except httpx.ProxyError as exc:
            logger.warning("Fixed catalogue transport failure: kind=%s", type(exc).__name__)
            raise ProxyError("Assigned fixed proxy connection failed") from None
        except httpx.TimeoutException as exc:
            logger.warning("Fixed catalogue transport failure: kind=%s", type(exc).__name__)
            # The fixed-route owner applies its local wait. Transport failures
            # are not a provider instruction to stop unrelated routes.
            raise Timeout("Fixed catalogue request timed out") from None
        except httpx.HTTPError as exc:
            logger.warning("Fixed catalogue transport failure: kind=%s", type(exc).__name__)
            raise ConnectionError("Fixed catalogue transport failed") from None

    def get(self, url, params=None):
        if url != CATALOGUE:
            raise ValueError("Fixed catalogue transport only permits its catalogue endpoint")
        self._budget.check()
        self.session.cookies.jar.clear_expired_cookies()
        try:
            token = self.session.cookies.get("access_token_web")
        except httpx.CookieConflict:
            token = None
            self.session.cookies.clear()
        if not token:
            self.session.cookies.clear()
            self._request("HEAD", ORIGIN, headers={"Accept": "application/json"})
            try:
                token = self.session.cookies.get("access_token_web")
            except httpx.CookieConflict:
                token = None
            if not token:
                self.session.cookies.clear()
                self._budget.pause_auth_refusal(60)
                raise FixedGuestSessionUnavailable("Anonymous catalogue token missing")
        try:
            anonymous_id = self.session.cookies.get("anon_id")
        except httpx.CookieConflict:
            self.session.cookies.clear()
            self._budget.pause_auth_refusal(60)
            raise FixedGuestSessionUnavailable("Anonymous catalogue cookies conflicted") from None
        headers = {"Accept": "application/json", "Referer": ORIGIN,
                   "Origin": ORIGIN.rstrip("/"), "Authorization": "Bearer " + token}
        if anonymous_id:
            headers["x-anon-id"] = anonymous_id
        return self._request("GET", url, params=params, headers=headers)
