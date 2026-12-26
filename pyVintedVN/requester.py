import json
import os
import random
import sqlite3
import sys
import threading
from contextlib import closing
from urllib.parse import urljoin, urlsplit

import requests
from requests.exceptions import HTTPError
from urllib3.util import Timeout

import db
import proxies
from polling import budget, retry_after_seconds

# Add the parent directory to sys.path to import logger
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from logger import get_logger
from pyVintedVN.settings import Urls

# Get logger for this module
logger = get_logger(__name__)
_proxy_lock = threading.Lock()


class CatalogueRouteUnavailable(RuntimeError):
    """A bounded sample cannot use the configured dynamic transport."""


class CatalogueSessionUnavailable(RuntimeError):
    """The guest session could not be established. No catalogue GET was sent."""


def _safe_guest_redirect(location, origin):
    """Return only known host names and fixed path categories, never URL input."""
    if not location:
        return "none", "none"
    try:
        parsed = urlsplit(urljoin(origin, location))
        if parsed.scheme != "https" or parsed.username or parsed.password:
            return "redacted", "other"
        host = parsed.hostname or ""
        known_hosts = {
            prefix + suffix for prefix in ("vinted.", "www.vinted.", "api.vinted.")
            for suffix in ("co.uk", "fr", "de", "nl", "it", "es", "be", "pt", "pl",
                           "lt", "com", "at", "lu", "cz", "sk", "ro", "hu", "se",
                           "dk", "fi", "hr", "gr", "ie")
        }
        safe_host = host if host in known_hosts else "external"
        category = {
            "": "root", "/": "root", "/catalog": "catalogue", "/catalog/": "catalogue",
            "/login": "login", "/member/general/login": "login",
            "/signup": "signup", "/member/signup": "signup",
        }.get(parsed.path, "other")
        return safe_host, category
    except (TypeError, ValueError):
        return "redacted", "other"


class Requester:
    """
    A class for handling HTTP requests to Vinted.

    This class manages session headers, cookies, and provides methods for making
    HTTP requests with retry logic for handling authentication issues.

    Since September 2026 the catalogue lives on api.vinted.<tld>/svc-catalogue and
    requires a bearer token. The token is the `access_token_web` cookie handed out
    by the www host on any plain request, so no account or API key is needed.
    """

    def __init__(self, debug=False, *, shared_config=False, single_attempt=False):
        """
        Initialize the Requester with default headers and session.

        Sets up the request headers with a randomly selected User-Agent,
        initializes the session, and configures default settings.

        Args:
            debug (bool, optional): Whether to print debug messages. Defaults to False.
            shared_config (bool): Catalogue workers share transport settings for
                at most one second. Other clients keep immediate settings reads.
        """

        # Add the parent directory to sys.path to import db
        sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

        self.locale = "www.vinted.fr"
        self.VINTED_AUTH_URL = f"https://{self.locale}/"
        self.MAX_RETRIES = 3
        self.session = requests.Session()
        self.debug = debug
        self.shared_config = shared_config
        self.single_attempt = single_attempt
        self.request_deadline = None
        self._refresh_headers()

        if self.debug:
            logger.debug(f"Using User-Agent: {self.HEADER['User-Agent']}")

    def _refresh_headers(self):
        """
        Keep the configured client identity stable throughout a worker session.

        No explicit Host header is set: requests derives it from the URL, which
        matters now that auth (www.vinted.<tld>) and data (api.vinted.<tld>) live
        on two different hosts.
        """
        # Catalogue workers share a one-second transport-only snapshot. Other
        # clients keep fresh reads on every call. Neither route holds a database
        # connection while parsing settings or making network requests.
        if self.shared_config:
            from catalogue_config import header_options

            user_agents, default_header_items = header_options()
            default_headers = dict(default_header_items)
        else:
            with db.connection_scope():
                user_agents_json = db.get_parameter("user_agents")
                default_headers_json = db.get_parameter("default_headers")

            user_agents = json.loads(user_agents_json) if user_agents_json else []
            default_headers = (
                json.loads(default_headers_json) if default_headers_json else {}
            )

        # Items.search sets the locale for every query. Do not draw a different
        # header for each request using the same session. Still pick up explicit
        # configuration changes from the normal transport snapshot.
        if self.shared_config:
            config = (self.locale, tuple(user_agents), default_header_items)
            if getattr(self, "_session_config", None) == config:
                return
            if hasattr(self, "_session_config"):
                self.session.cookies.clear()
                for key in self.HEADER:
                    self.session.headers.pop(key, None)
            self._session_config = config
        self.HEADER = {
            "User-Agent": random.choice(user_agents) if user_agents else "Mozilla/5.0",
            **(default_headers or {}),
        }
        self.session.headers.update(self.HEADER)

    def set_locale(self, locale):
        """
        Set the locale of the requester.

        Updates the authentication URL and headers to use the specified locale.

        Args:
            locale (str): The locale domain to use (e.g., 'www.vinted.fr', 'www.vinted.de')
        """
        self.locale = locale
        self.VINTED_AUTH_URL = f"https://{locale}/"
        self._refresh_headers()
        if self.debug:
            logger.debug(
                f"Locale set to {locale} with User-Agent: {self.HEADER['User-Agent']}"
            )

    def get_api_host(self):
        """
        Return the API host matching the current locale.

        'www.vinted.nl' becomes 'api.vinted.nl'. Locales that do not carry the
        'www.' prefix simply get 'api.' prepended.

        Returns:
            str: The host serving the catalogue API.
        """
        locale = self.locale
        locale = locale.removeprefix(Urls.VINTED_AUTH_HOST_PREFIX)
        return f"{Urls.VINTED_API_HOST_PREFIX}{locale}"

    def _auth_headers(self):
        """
        Build the per-request authentication headers for the catalogue API.

        Returns:
            dict: Authorization and anonymous-id headers, plus a Referer the API expects.
        """
        headers = {
            "Accept": "application/json",
            "Referer": self.VINTED_AUTH_URL,
            "Origin": self.VINTED_AUTH_URL.rstrip("/"),
        }
        token = self.session.cookies.get("access_token_web")
        anon_id = self.session.cookies.get("anon_id")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if anon_id:
            headers["x-anon-id"] = anon_id
        return headers

    def get(self, url, params=None):
        """
        Make a GET request with retry logic.

        An expired session (401) can be refreshed. A forbidden request (403)
        stops catalogue work without replaying it.

        Args:
            url (str): The URL to request
            params (dict, optional): Query parameters for the request

        Returns:
            requests.Response: The response object if successful

        Raises:
            HTTPError: If the request fails after all retries
        """

        # Set a random proxy for this request
        budget.check()
        if self.single_attempt:
            self._use_static_route()
            return self._get_once(url, params)
        with _proxy_lock:
            if self.shared_config:
                from catalogue_config import snapshot

                proxy_configured = proxies.configure_proxy(
                    self.session,
                    last_proxy_check_time=snapshot()["last_proxy_check_time"],
                )
            else:
                proxy_configured = proxies.configure_proxy(self.session)
        if self.debug and proxy_configured:
            logger.debug(f"Using proxy: {self.session.proxies}")

        # The API is token-gated, so make sure we hold one before the first call.
        if self.shared_config:
            self.session.cookies.clear_expired_cookies()
        if not self.session.cookies.get("access_token_web"):
            self.set_cookies()

        tried = 0
        timeout = (
            Timeout(total=self.request_deadline, connect=1, read=2.5)
            if self.request_deadline is not None
            else (5, 10)
        )
        while tried < self.MAX_RETRIES:
            tried += 1
            budget.check()
            with self.session.get(
                url, params=params, headers=self._auth_headers(), timeout=timeout
            ) as response:
                if response.status_code == 200:
                    return response
                elif response.status_code == 429 or response.status_code >= 500:
                    retry_after = response.headers.get("Retry-After")
                    if response.status_code == 429 or retry_after:
                        seconds = retry_after_seconds(retry_after)
                        budget.pause(seconds, rate_limited=response.status_code == 429)
                    else:
                        seconds = budget.pause_server_error()
                    logger.warning(
                        "Vinted HTTP %s; all searches backing off for %.1fs",
                        response.status_code,
                        seconds,
                    )
                    return response
                elif response.status_code == 403 or (
                    response.status_code == 401 and (
                        tried == self.MAX_RETRIES or "Retry-After" in response.headers
                    )
                ):
                    budget.pause_auth_refusal(retry_after_seconds(response.headers.get("Retry-After")))
                    logger.warning(
                        "Vinted catalogue refused HTTP %s; all searches waiting %.1fs before gradual recovery",
                        response.status_code, budget.remaining(),
                    )
                    return response
                elif response.status_code == 401 and tried < self.MAX_RETRIES:
                    logger.warning(
                        f"Token rejected ({response.status_code}), refreshing {tried}/{self.MAX_RETRIES}"
                    )
                    self.set_cookies()
                elif tried == self.MAX_RETRIES:
                    return response

        # This should only happen if the loop exits without returning
        raise HTTPError(
            f"Failed to get a valid response after {self.MAX_RETRIES} attempts"
        )

    def _use_static_route(self):
        # Trial requests cannot trigger legacy proxy-list downloads, proxy
        # connectivity probes, or change egress after a provider refusal.
        with db.connection_scope():
            link = db.get_parameter("proxy_list_link")
            listed = db.get_parameter("proxy_list") or ""
            check = db.get_parameter("check_proxies") == "True"
        routes = [route.strip() for route in listed.split(";") if route.strip()]
        if link or len(routes) > 1 or (routes and check):
            raise CatalogueRouteUnavailable("A single configured route is required for a bounded sample.")
        route = routes[0] if routes else None
        if getattr(self, "_trial_route", route) != route:
            self.session.cookies.clear()
        self._trial_route = route
        self.session.proxies.clear()
        if route:
            self.session.proxies.update(proxies.convert_proxy_string_to_dict(route))

    def _get_once(self, url, params):
        """Use the normal public guest handshake once, with no retry or redirect."""
        if not self.session.cookies.get("access_token_web"):
            with self.session.head(self.VINTED_AUTH_URL, timeout=(4, 8), allow_redirects=False) as response:
                if not (200 <= response.status_code < 300 and self.session.cookies.get("access_token_web")):
                    raise HTTPError("Catalogue guest session unavailable", response=response)
        budget.check()
        with self.session.get(
            url, params=params, headers=self._auth_headers(),
            timeout=(4, 8), allow_redirects=False,
        ) as response:
            return response

    def post(self, url, params=None):
        """
        Make a POST request.

        Args:
            url (str): The URL to request
            params (dict, optional): Parameters for the request

        Returns:
            requests.Response: The response object if successful

        Raises:
            HTTPError: If the request fails
        """
        # Set a random proxy for this request
        with _proxy_lock:
            proxy_configured = proxies.configure_proxy(self.session)
        if self.debug and proxy_configured:
            logger.debug(f"Using proxy: {self.session.proxies}")

        response = self.session.post(url, params)
        response.raise_for_status()
        return response

    def set_cookies(self):
        """
        Reset and fetch new cookies for authentication.

        Clears the current session cookies and makes a HEAD request to the Vinted
        www host, which hands back both `access_token_web` (the API bearer token)
        and `anon_id`. HEAD is enough and avoids downloading the ~2MB homepage.
        """
        budget.check()
        # Authentication cookies can be persistent (discard=False). Clearing
        # only session cookies sends the rejected token back to the auth host,
        # which can leave every worker stuck in the same 401 refresh loop.
        self.session.cookies.clear()
        try:
            response = self.session.head(self.VINTED_AUTH_URL, timeout=(5, 10))
            if self.shared_config:
                self._log_guest_transport(response)
            if response.status_code in (401, 403):
                budget.pause_auth_refusal(retry_after_seconds(response.headers.get("Retry-After")))
                logger.warning("Catalogue session refused HTTP %s, waiting %.1fs",
                               response.status_code, budget.remaining())
                response.raise_for_status()
            if response.status_code == 429 or response.status_code >= 500:
                budget.pause(
                    retry_after_seconds(response.headers.get("Retry-After")),
                    rate_limited=response.status_code == 429,
                )
                response.raise_for_status()
            if self.shared_config and (
                not 200 <= response.status_code < 300
                or not self.session.cookies.get("access_token_web")
            ):
                self.session.cookies.clear()
                budget.pause_auth_refusal(retry_after_seconds(response.headers.get("Retry-After")))
                logger.warning("Catalogue session unavailable (HTTP %s), waiting %.1fs",
                               response.status_code, budget.remaining())
                response.raise_for_status()
                raise CatalogueSessionUnavailable("Missing guest session")
            if not self.session.cookies.get("access_token_web"):
                logger.warning(
                    f"No access_token_web cookie returned by {self.VINTED_AUTH_URL}"
                )
            elif self.debug:
                logger.debug("Cookies set!")
        except HTTPError:
            # Preserve the refusal and its status for the scheduler.
            if self.shared_config:
                # Requests may store Set-Cookie even on an unsuccessful HEAD.
                self.session.cookies.clear()
            raise
        except Exception:
            if self.shared_config:
                # Never fall through to a request without a valid session.
                self.session.cookies.clear()
                raise
            if self.debug:
                logger.exception("There was an error fetching cookies for vinted")

    def _log_guest_transport(self, response):
        """Observe an ordinary bootstrap; no probes, secrets or transport edits."""
        configured_count, linked, checked = -1, "unknown", "unknown"
        try:
            # Advisory reads never wait for a writer or change connection
            # settings used by the account or purchase workers.
            with closing(sqlite3.connect(db.DB_PATH, timeout=0)) as conn:
                settings = dict(conn.execute(
                    "SELECT key,value FROM parameters "
                    "WHERE key IN ('proxy_list','proxy_list_link','check_proxies')"
                ))
            configured_count = sum(bool(part.strip()) for part in (settings.get("proxy_list") or "").split(";"))
            linked = bool(settings.get("proxy_list_link"))
            checked = settings.get("check_proxies") == "True"
        except (sqlite3.Error, TypeError, ValueError):
            pass
        host, path_category = _safe_guest_redirect(response.headers.get("Location"), self.VINTED_AUTH_URL)
        logger.info(
            "Catalogue guest transport: status=%s configured_proxy_count=%s "
            "proxy_list_link_configured=%s check_proxies=%s selected_https_proxy=%s "
            "trust_env=%s environment_proxy_present=%s redirect_host=%s redirect_path_category=%s",
            response.status_code, configured_count, linked, checked,
            bool(self.session.proxies.get("https")), bool(self.session.trust_env),
            any(os.environ.get(key) for key in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")),
            host, path_category,
        )

    def update_cookies(self, cookies: dict):
        """
        Update the session cookies with the provided dictionary.

        Args:
            cookies (dict): Dictionary of cookies to update
        """
        self.session.cookies.update(cookies)
        if self.debug:
            logger.debug(f"Cookies manually updated ({len(cookies)} cookies received)")

    # Alias for backward compatibility
    setLocale = set_locale
    setCookies = set_cookies


# Singleton instance of the Requester class
requester = Requester()
