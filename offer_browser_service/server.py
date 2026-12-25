"""Private, disposable native-UI inquiry worker. Never submits offers/messages.

Run in a separate non-root Railway container with no app secrets, database,
volume or public domain. The container is the isolation boundary: Chromium's
nested namespace sandbox is unavailable in this runtime. Browser processes
receive only OS environment variables, not the broker authentication token.
"""
import hmac
import ipaddress
import json
import multiprocessing
import os
import re
import signal
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

ID = re.compile(r"[1-9][0-9]{0,23}\Z")
INQUIRY_URL = "https://api.vinted.co.uk/messaging/main/inquiries"
CONVERSATION_ID = re.compile(r"(?:[0-9]{1,24}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\Z")
COOKIE_NAMES = {"access_token_web", "refresh_token_web", "anon_id", "csrf_token", "datadome"}
LOCK = threading.Lock()


def browser_environment():
    return {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": "/tmp", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "DISPLAY": os.environ.get("DISPLAY", ""),
            "XAUTHORITY": os.environ.get("XAUTHORITY", "")}


class VintedRefused(Exception):
    pass


class InquiryPostRefused(VintedRefused):
    """The selected chat POST was refused before any offer could be attempted."""


def refusal_media(response):
    media = response.headers.get("content-type", "").split(";", 1)[0].lower()
    return media if media in {"text/html", "text/plain", "application/json"} else "other"


def open_page(page, url, stage):
    wait = "commit" if stage == "conversation" else "domcontentloaded"
    response = page.goto(url, wait_until=wait, timeout=20000)
    status = response.status if response else 0
    print("Native inquiry page: stage=" + stage + " http=" + str(status), flush=True)
    if status == 403:
        print("Native inquiry refusal media: " + refusal_media(response), flush=True)
        raise VintedRefused()
    if status >= 400:
        raise ValueError("page_unavailable")
    return response


def request_allowed(request, job):
    # Binary analytics requests must be denied without decoding their body.
    p = urlsplit(request.url)
    body = None
    if request.method == "POST":
        if (p.hostname, p.path) not in (("api.vinted.co.uk", "/messaging/main/inquiries"),
                                       ("www.vinted.co.uk", "/web/api/auth/refresh")):
            return False
        try:
            body = request.post_data
        except UnicodeDecodeError:
            return False
    return allowed_request(request.url, request.method, body, job)


def validate(data):
    if not isinstance(data, dict) or set(data) != {"item_id", "recipient_id", "account_id", "cookies", "proxy"}:
        raise ValueError("input")
    if any(not isinstance(data[k], str) or not ID.fullmatch(data[k]) for k in ("item_id", "recipient_id", "account_id")):
        raise ValueError("input")
    if data["recipient_id"] == data["account_id"]:
        raise ValueError("input")
    proxy = data["proxy"]
    if not isinstance(proxy, dict) or set(proxy) - {"server", "username", "password"}:
        raise ValueError("proxy")
    p = urlsplit(proxy.get("server", ""))
    if p.scheme not in ("http", "https") or not p.hostname or not p.port or p.username or p.path or p.query or p.fragment:
        raise ValueError("proxy")
    # Only the already configured public proxy is accepted; never fall back to
    # direct egress, a loopback target or Railway's private service network.
    if any(not ipaddress.ip_address(row[4][0]).is_global for row in socket.getaddrinfo(p.hostname, p.port, type=socket.SOCK_STREAM)):
        raise ValueError("proxy")
    records = data["cookies"]
    if not isinstance(records, list) or not 1 <= len(records) <= 20:
        raise ValueError("cookies")
    cookies = []
    for c in records:
        if (not isinstance(c, dict) or c.get("name") not in COOKIE_NAMES
                or c.get("domain") not in (".vinted.co.uk", "vinted.co.uk", "www.vinted.co.uk", ".www.vinted.co.uk", "api.vinted.co.uk")
                or not isinstance(c.get("value"), str) or not 1 <= len(c["value"]) <= 16384
                or not isinstance(c.get("path"), str) or not c["path"].startswith("/")
                or type(c.get("secure")) is not bool
                or (c["name"] in ("access_token_web", "refresh_token_web") and c["secure"] is not True)):
            raise ValueError("cookies")
        cookie = {k: c[k] for k in ("name", "value", "domain", "path", "secure")}
        # Ancillary cookies may be set without Secure by Vinted. Narrow their
        # transport to HTTPS in this worker; never loosen an auth cookie.
        cookie["secure"] = True
        cookie["httpOnly"] = c["name"] in ("access_token_web", "refresh_token_web")
        if c.get("expires") is not None:
            if type(c["expires"]) not in (int, float):
                raise ValueError("cookies")
            cookie["expires"] = c["expires"]
        cookies.append(cookie)
    if not any(c["name"] == "access_token_web" for c in cookies):
        raise ValueError("cookies")
    return cookies, proxy


def allowed_request(url, method, body, job):
    try:
        p = urlsplit(url)
        if p.scheme != "https" or p.port not in (None, 443) or p.username or p.password:
            return False
        host = p.hostname or ""
        official = host in ("www.vinted.co.uk", "api.vinted.co.uk") or host.endswith((".vinted.com", ".vinted.net"))
        if not official:
            return False
        if method in ("GET", "HEAD", "OPTIONS"):
            return True
        if method != "POST":
            return False
        if url == INQUIRY_URL:
            return json.loads(body or "null") == {"item_ids": [job["item_id"]], "receiver_id": job["recipient_id"]}
        return host == "www.vinted.co.uk" and p.path == "/web/api/auth/refresh" and not p.query and not body
    except (ValueError, TypeError):
        return False


class NativeInquiry:
    """Allow one selected site inquiry and bind its result to the exact request."""

    def __init__(self, job):
        self.job = job
        self.started = False
        self.sent = False
        self.stopped = False
        self.refresh_started = False

    def route(self, route):
        request = route.request
        if self.stopped or not request_allowed(request, self.job):
            return route.abort()
        if request.method == "POST" and request.url == INQUIRY_URL:
            if not self.started or self.sent:
                return route.abort()
            self.sent = True
        elif request.method == "POST":
            # The only other permitted write is a session refresh. A timeout
            # after starting that write cannot be declared safe to repeat.
            self.refresh_started = True
        return route.continue_()

    def terminal_response(self, response):
        if response.url != INQUIRY_URL:
            return False
        method = response.request.method
        if method not in ("OPTIONS", "POST"):
            return False
        status = response.status
        print("Native inquiry API response: method=" + method + " http=" + str(status), flush=True)
        if method == "OPTIONS" and 200 <= status < 300:
            return False
        self.stopped = True
        return True

    def open(self, page):
        url = ("https://www.vinted.co.uk/inbox/want_it?receiver_id=" + self.job["recipient_id"]
               + "&item_id=" + self.job["item_id"])
        # Subscribe before navigating. Never wait for a URL change after a
        # failed preflight or POST, or rely on localized, rendered links.
        with page.expect_response(self.terminal_response, timeout=25000) as result:
            self.started = True
            open_page(page, url, "conversation")
        response = result.value
        if response.status == 403:
            print("Native inquiry refusal media: " + refusal_media(response), flush=True)
            # Preserve the failure stage only. Never inspect the refusal body
            # or classify navigation, preflight or a challenge page as a POST.
            if (self.sent and response.request.method == "POST"
                    and request_allowed(response.request, self.job)
                    and refusal_media(response) == "application/json"
                    and not any(key in response.headers for key in (
                        "retry-after", "www-authenticate", "cf-mitigated", "x-datadome"
                    ))):
                raise InquiryPostRefused()
            raise VintedRefused()
        if (not 200 <= response.status < 300 or response.request.method != "POST"
                or not self.sent or not request_allowed(response.request, self.job)):
            raise ValueError("inquiry")
        payload = response.json()
        cid = payload.get("conversation_id") if isinstance(payload, dict) else None
        if type(cid) not in (str, int) or not CONVERSATION_ID.fullmatch(str(cid)):
            raise ValueError("conversation")
        # MSJ independently checks the account, then GETs and validates the
        # conversation, recipient and item before it can submit an offer.
        return str(cid)


def inquiry(data, report):
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    from playwright.sync_api import sync_playwright
    try:
        cookies, proxy = validate(data)
    except ValueError as exc:
        category = str(exc) if str(exc) in {"input", "proxy", "cookies"} else "other"
        print("Native inquiry validation stopped: category=" + category, flush=True)
        if category == "cookies" and isinstance(data.get("cookies"), list):
            print("Native inquiry cookie metadata: count=" + str(len(data["cookies"]))
                  + " insecure=" + str(sum(c.get("secure") is not True for c in data["cookies"] if isinstance(c, dict))), flush=True)
        raise
    print("Native inquiry stage: validated", flush=True)
    print("Native inquiry existing security cookie: present=" + str(any(c["name"] == "datadome" for c in cookies)), flush=True)
    with sync_playwright() as pw:
        # Keep 30s launch + 20s homepage + 25s inquiry under the child deadline.
        try:
            browser = pw.chromium.launch(
                headless=True, channel="chromium", chromium_sandbox=False, proxy=proxy, timeout=30000,
                env=browser_environment(),
            )
        except PlaywrightTimeout:
            print("Native inquiry startup timeout: stage=launch", flush=True)
            report(503, {"error": "browser_not_started"})
            return
        try:
            print("Native inquiry stage: browser_started", flush=True)
            context = browser.new_context(locale="en-GB", accept_downloads=False, service_workers="block")
            context.add_cookies(cookies)
            action = NativeInquiry(data)
            context.route("**/*", action.route)
            context.route_web_socket("**/*", lambda ws: ws.close())
            page = context.new_page()
            context.on("page", lambda opened: opened.close() if opened is not page else None)
            page.set_default_timeout(5000)
            # Use the site's normal entry page before opening the conversation,
            # allowing its ordinary first-party session initialization to run.
            # A refusal can arrive before DOMContentLoaded. Never turn such a
            # response or an unconfirmed refresh into a transient startup error.
            startup_errors = set()

            def observe_startup(response):
                if not action.started and response.status >= 400 and (
                    response.status == 403 or response.request.is_navigation_request()
                    or response.request.method == "POST"
                ):
                    startup_errors.add(response.status)

            page.on("response", observe_startup)
            try:
                open_page(page, "https://www.vinted.co.uk/", "homepage")
            except PlaywrightTimeout:
                if 403 in startup_errors:
                    raise VintedRefused() from None
                if startup_errors or action.refresh_started or action.started or action.sent:
                    raise
                print("Native inquiry startup timeout: stage=homepage", flush=True)
                report(503, {"error": "browser_not_started"})
                return
            if 403 in startup_errors:
                raise VintedRefused()
            if startup_errors:
                raise ValueError("startup_response")
            # From here on even a navigation timeout may follow an actual POST.
            cid = action.open(page)
            returned = [c for c in context.cookies() if c["name"] in COOKIE_NAMES]
            report(200, {"conversation_id": cid, "cookies": returned})
        except InquiryPostRefused:
            report(403, {"error": "vinted_refused", "stage": "inquiry_post"})
        except VintedRefused:
            report(403, {"error": "vinted_refused"})
        finally:
            print("Native inquiry stage: browser_closing", flush=True)
            browser.close()


def preflight(data, report):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, channel="chromium", chromium_sandbox=False,
                                     timeout=30000, env=browser_environment())
        try:
            browser.new_page().goto("about:blank", timeout=5000)
            report(200, {"ready": True})
        finally:
            browser.close()


def browser_child(action, data, sender):
    # Give the disposable browser its own process group and no broker token.
    os.setsid()
    os.environ.pop("MSJ_BROWSER_TOKEN", None)
    try:
        def report(code, result):
            # Send the confirmed outcome before any potentially stuck cleanup.
            sender.send_bytes(json.dumps([code, result], separators=(",", ":")).encode())
        action(data, report)
    except Exception as exc:
        print("Native browser stopped: error_type=" + type(exc).__name__, flush=True)
    finally:
        sender.close()


def run_browser(action, data, timeout=80):
    # Playwright timeouts alone cannot interrupt a blocked driver or close().
    # Bound both operations below the calling service's 100-second timeout.
    ctx = multiprocessing.get_context("spawn")
    receiver, sender = ctx.Pipe(duplex=False)
    child = ctx.Process(target=browser_child, args=(action, data, sender))
    try:
        child.start()
        sender.close()
        if not receiver.poll(timeout):
            raise TimeoutError("browser_deadline")
        code, result = json.loads(receiver.recv_bytes(65536))
        return code, result
    finally:
        sender.close()
        receiver.close()
        if child.pid is not None:
            child.join(timeout=2)
            if child.is_alive():
                print("Native browser cleanup: deadline reached", flush=True)
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    # Startup stalled before the child created its own group.
                    child.kill()
                child.join(timeout=2)
            child.close()


class Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, *_):
        pass  # request paths, headers, bodies and cookies are never logged

    def reply(self, code, value):
        body = json.dumps(value, separators=(",", ":")).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply(200 if self.path == "/health" else 404, {"ready": self.path == "/health"})

    def do_POST(self):
        token = os.environ.get("MSJ_BROWSER_TOKEN", "")
        provided = self.headers.get("Authorization", "")
        if len(token) < 32 or not provided.isascii() or not hmac.compare_digest(provided, "Bearer " + token):
            self.reply(401, {"error": "unauthorized"})
            return
        if self.path not in ("/preflight", "/inquiry"):
            self.reply(404, {"error": "unsupported"})
            return
        data = None
        if self.path == "/inquiry":
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 65536:
                    raise ValueError("size")
                data = json.loads(self.rfile.read(size))
            except (ValueError, TypeError):
                self.reply(400, {"error": "invalid_input"})
                return
        if not LOCK.acquire(blocking=False):
            self.reply(409, {"error": "busy"})
            return
        try:
            action = preflight if self.path == "/preflight" else inquiry
            code, result = run_browser(action, data)
        except Exception as exc:
            # Unknown outcomes are never retried or treated as confirmed.
            print("Native browser unconfirmed: error_type=" + type(exc).__name__, flush=True)
            if self.path == "/preflight":
                code, result = 503, {"ready": False}
            else:
                code, result = 422, {"error": "browser_action_not_confirmed"}
        finally:
            LOCK.release()
        self.reply(code, result)


if __name__ == "__main__":
    if len(os.environ.get("MSJ_BROWSER_TOKEN", "")) < 32:
        raise SystemExit("Missing private worker authentication")
    print("Private inquiry worker ready; one disposable browser at a time", flush=True)
    Server(("::", int(os.environ.get("PORT", "8080"))), Handler).serve_forever()
