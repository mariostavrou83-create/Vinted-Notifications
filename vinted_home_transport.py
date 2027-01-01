"""Bounded read-only Home reads on an already verified account client."""

import math
import re
import time
from contextlib import closing
from email.utils import parsedate_to_datetime
from types import SimpleNamespace
from urllib.parse import urljoin, urlsplit

import requests

import vinted_buyer as buyer
import vinted_seller as seller
from search_settings import connection
from vinted_accounts import account_scope, client_account, current_role, separated
from vinted_buyer_priority import yield_to_purchase
from vinted_http import NAVIGATION_HEADERS, BrowserSession, PageLimitExceeded

MAX_HTML_BYTES = 4 * 1024 * 1024
PAGE_TIMEOUT = (4, 8)
# Every read also checks the exact saved account and session before and after use.
VERIFY_SECONDS = 120


class HomeReadTimeout(buyer.BuyerError):
    """A read-only Home request timed out before receiving response headers."""

    def __init__(self, stage):
        super().__init__("Home discovery read timed out.", reason="network", stage=stage)


class HomeReader:
    """Reuse a recently verified connection only for the same selected Home account."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.client = None
        self.verify_at = 0

    def close(self):
        if self.client is not None:
            self.client.session.close()
            self.client = None

    def current_session(self):
        if self.client is None or self.client._verified_session is None:
            return False
        user_id, seal, _ = self.client._verified_session
        role = self.client.account_role
        if role not in {"seller", "buyer"}:
            return False
        with closing(connection()) as conn:
            return conn.execute(
                f"SELECT 1 FROM vinted_{role} WHERE id=1 AND user_id=? AND session=? AND verified_at>0",
                (user_id, seal),
            ).fetchone() is not None

    def fetch(self, role, url):
        from vinted_home_controls import source_selected
        if not source_selected(role):
            raise buyer.BuyerError("This Home feed is not selected.", reason="account_changed")
        account = seller if role == "seller" else buyer
        with account_scope(role), account.exclusive():
            if current_role() != role:
                self.close()
                raise buyer.BuyerError("Home account did not match.", reason="account_changed")
            yield_to_purchase()
            try:
                if self.clock() >= self.verify_at or self.client is None or self.client.account_role != role or not self.current_session():
                    self.close()
                    try:
                        self.client = account.connected_client(solve_challenges=False, allow_refresh=False)
                    except buyer.BuyerError as exc:
                        # The account client wraps transport failures in BuyerError.
                        # Only a positively identified, unanswered identity GET
                        # may recheck sooner. A new client must still pass identity.
                        cause = exc.__context__
                        if (
                            exc.reason == "network" and exc.stage == "identity"
                            and exc.status is None and exc.retry_after == 0
                            and isinstance(cause, requests.Timeout)
                            and getattr(cause, "unanswered_get", False) is True
                        ):
                            raise HomeReadTimeout("identity") from None
                        raise
                    self.verify_at = self.clock() + VERIFY_SECONDS
                    if self.client.account_role != role or not self.current_session():
                        raise buyer.BuyerError("Home account did not match.", reason="account_changed")
                result = read_html(self.client, url)
                if not self.current_session():
                    raise buyer.BuyerError("The saved Home connection changed.", reason="saved_session")
                return result
            except Exception:
                # An auth rejection, replacement session or broken connection
                # must pass a fresh seller identity read before it is reused.
                self.close()
                raise


def _verified_buyer_snapshot():
    with closing(connection()) as conn:
        if not separated(conn):
            return None
        row = conn.execute("""SELECT user_id,session,network FROM vinted_buyer b
            WHERE id=1 AND user_id IS NOT NULL AND session IS NOT NULL AND verified_at>0
            AND NOT EXISTS(SELECT 1 FROM vinted_seller s WHERE s.user_id=b.user_id)""").fetchone()
        return tuple(row) if row else None


def read_comparison_buyer_home(started_at):
    """Use the verified buyer snapshot in memory for one passive Home GET."""
    from vinted_home_comparison import permits_buyer_read

    with account_scope("buyer"), buyer.exclusive(background=True):
        if not permits_buyer_read(started_at):
            raise buyer.BuyerError("Buying Home comparison is unavailable.", reason="account_unavailable")
        yield_to_purchase()
        snapshot = _verified_buyer_snapshot()
        if not snapshot:
            raise buyer.BuyerError("Buying Home account is unavailable.", reason="account_unavailable")
        user_id, seal, _ = snapshot
        try:
            saved = buyer.decrypt(seal, existing_key_only=True)
            if not isinstance(saved, dict):
                raise buyer.BuyerError("Buying Home session is unavailable.", reason="account_unavailable")
            client = buyer.Client(saved, existing_key_only=True)
        except (OSError, buyer.BuyerError):
            raise buyer.BuyerError("Buying Home session is unavailable.", reason="account_unavailable") from None
        try:
            url = buyer.BASE + "/"
            prepared = client.session.prepare_request(requests.Request("GET", url))
            if client.account_role != "buyer" or not any(
                cookie.strip().startswith("access_token_web=")
                for cookie in prepared.headers.get("Cookie", "").split(";")
            ):
                raise buyer.BuyerError("Buying Home session is unavailable.", reason="account_unavailable")
            client.bind_verified_session(user_id, seal, saved)
            result = read_html(client, url, persist=False)
            if _verified_buyer_snapshot() != snapshot:
                raise buyer.BuyerError("The saved Home connection changed.", reason="saved_session")
            return result
        finally:
            client.session.close()


def _incomplete_read(response, stage):
    # A broken stream can still carry a status and a mandatory Retry-After.
    # Classify headers without attempting to read the failed body a second time.
    if response is not None:
        if response.status_code != 200 or "Retry-After" in response.headers:
            headers_only = SimpleNamespace(status_code=response.status_code, headers=response.headers, text="")
            return buyer.response_error(headers_only, None, "request")
        # An incomplete response cannot establish whether the account was challenged.
        stage = "request"
    return buyer.BuyerError("Home discovery read did not complete.", reason="network", stage=stage)


def same_item_redirect(response, requested_url):
    """Recognize a canonical item redirect without following or exposing it."""
    if response.status_code not in (301, 302, 303, 307, 308):
        return False
    location = response.headers.get("Location", "")
    if (
        not isinstance(location, str)
        or not location
        or len(location) > 4096
        or any(ord(char) <= 32 for char in location)
    ):
        return False
    try:
        source = urlsplit(requested_url)
        target = urlsplit(urljoin(requested_url, location))
        original = re.fullmatch(r"/items/([0-9]{1,20})(?:-[\w-]+)?", source.path)
        redirected = re.fullmatch(r"/items/([0-9]{1,20})(?:-[\w-]+)?/?", target.path)
        return bool(
            original
            and redirected
            and original[1] == redirected[1]
            and target.scheme == "https"
            and target.netloc == "www.vinted.co.uk"
            and not target.query
            and not target.fragment
        )
    except ValueError:
        return False


def response_time(headers, started):
    """Age is evaluated from the response generation time, never receipt time."""
    try:
        stamp = parsedate_to_datetime(headers.get("Date", ""))
        if stamp.tzinfo is None:
            raise ValueError
        generated = stamp.timestamp()
        age = headers.get("Age", "0")
        if not re.fullmatch(r"[0-9]{1,8}", age):
            raise ValueError
        if not math.isfinite(generated) or generated > started + 5:
            raise ValueError
        # RFC 9111 §4.2.3 takes the greater of apparent age and corrected
        # Age. Expressed as an origin time, that is the earlier timestamp.
        # Using request start here also accounts for time spent in transit.
        return min(generated, started - int(age))
    except (ValueError, TypeError, OverflowError):
        raise buyer.BuyerError(
            "Home discovery could not verify response freshness.",
            reason="response_time_unverified",
        ) from None


def _get_page(session, url, *, reuse_connection):
    headers = {
        **NAVIGATION_HEADERS,
        "Content-Type": None,
        "Origin": None,
        "Cache-Control": "no-cache",
    }
    if reuse_connection and isinstance(session, BrowserSession):
        # Streaming in the pinned SDK clones the handle for each request and
        # only bounds low-speed periods. The callback path reuses the verified
        # client's connection and enforces connect + read as a total deadline.
        return session.get_home_page(
            url, headers=headers, timeout=PAGE_TIMEOUT, max_bytes=MAX_HTML_BYTES
        )
    return session.get(
        url, headers=headers, timeout=PAGE_TIMEOUT, allow_redirects=False, stream=True
    )


@client_account
def read_html(client, url, *, persist=True):
    """One GET, no redirects, renewal, solver tasks, checkout or payment."""
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.netloc != "www.vinted.co.uk"
        or parts.query
        or parts.fragment
        or not (
            parts.path == "/"
            or re.fullmatch(r"/items/[0-9]{1,20}(?:-[\w-]+)?", parts.path)
        )
    ):
        raise buyer.BuyerError("Invalid Home discovery URL.", reason="home_url")
    if client._verified_session is None:
        raise buyer.BuyerError(
            "Home discovery requires a verified account.", reason="home_identity"
        )
    yield_to_purchase()
    started = time.time()
    response = None
    page_stage = "listing_page" if parts.path.startswith("/items/") else "request"
    reading_page = False
    try:
        with client.accepted_response_cookies("home_discovery"):
            reading_page = True
            # The passive comparison uses a disposable, read-only snapshot.
            response = _get_page(client.session, url, reuse_connection=persist)
            if response.status_code == 429:
                # The status and headers are sufficient to enforce the wait.
                raise _incomplete_read(response, "request")
            body = bytearray()
            for chunk in response.iter_content(65536):
                body.extend(chunk)
                if len(body) > MAX_HTML_BYTES:
                    if response.status_code != 200 or "Retry-After" in response.headers:
                        raise _incomplete_read(response, "request")
                    raise buyer.BuyerError(
                        "Home discovery page exceeded its bound.",
                        reason="response_too_large",
                    )
            html = body.decode("utf-8", errors="strict")
            # Use a bounded response for the existing error classifier only.
            response._content = bytes(body)
            response._content_consumed = True
            reading_page = False
            data = buyer.homepage_data(response)
            if response.status_code != 200 or buyer.security_challenge(response, data):
                stage = "request" if "Retry-After" in response.headers else page_stage
                error = buyer.response_error(response, data, stage)
                if (error.reason == "redirect" and "Retry-After" not in response.headers
                        and same_item_redirect(response, url)):
                    raise buyer.BuyerError(
                        "Home listing was redirected and skipped.",
                        response.status_code,
                        reason="listing_redirect",
                    )
                raise error
            from vinted_home_feed import has_signin_navigation
            if has_signin_navigation(html):
                # A signed-out HTML page may also set guest cookies. Let the
                # ordinary same-account check decide whether the saved login is valid.
                raise buyer.BuyerError(
                    "Vinted returned its signed-out page.", reason="source_unavailable", stage=page_stage
                )
            if persist:
                client.update_tokens(response, {})
        if persist:
            token = buyer.csrf_from_html(html)
            if token:
                client.csrf = token
                client.headers()
            client.persist_session()
        observed_at = response_time(response.headers, started)
        return html, observed_at
    except (requests.RequestException, UnicodeError) as exc:
        failed_response = response if response is not None else getattr(exc, "response", None)
        if isinstance(exc, PageLimitExceeded) and (
            failed_response is None
            or (failed_response.status_code == 200 and "Retry-After" not in failed_response.headers)
        ):
            raise buyer.BuyerError(
                "Home discovery page exceeded its bound.", reason="response_too_large"
            ) from None
        if (
            reading_page and failed_response is None and isinstance(exc, requests.Timeout)
            and getattr(exc, "unanswered_get", True) is True
        ):
            raise HomeReadTimeout(page_stage) from None
        # Identity and session maintenance errors never acquire listing scope.
        raise _incomplete_read(failed_response, page_stage if reading_page else "request") from None
    finally:
        if response is not None:
            response.close()
