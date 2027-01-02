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
import secrets
import signal
import socket
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

ID = re.compile(r"[1-9][0-9]{0,23}\Z")
INQUIRY_URL = "https://api.vinted.co.uk/messaging/main/inquiries"
CONVERSATION_ID = re.compile(r"(?:[0-9]{1,24}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\Z")
COOKIE_NAMES = {"access_token_web", "refresh_token_web", "anon_id", "csrf_token", "datadome"}
LOCK = threading.Lock()
PREPARED_TTL = 30
PREPARED_REUSE_RESERVE = 15
PREPARED = None


@contextmanager
def measured(stage):
    started = time.monotonic()
    outcome = "error"
    try:
        yield
        outcome = "ok"
    finally:
        try:
            print("Native inquiry timing: stage=" + stage + " seconds="
                  + format(time.monotonic()-started, ".3f") + " outcome=" + outcome, flush=True)
        except Exception:
            pass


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
    navigation_started = time.monotonic()

    def document_headers(response):
        try:
            if (response.request.is_navigation_request()
                    and response.frame == page.main_frame):
                print("Native inquiry timing: stage=" + stage + "_document_headers seconds="
                      + format(time.monotonic()-navigation_started, ".3f")
                      + " http=" + str(response.status), flush=True)
        except Exception:
            pass

    page.on("response", document_headers)
    try:
        with measured(stage + "_navigation"):
            response = page.goto(url, wait_until=wait, timeout=20000)
    finally:
        page.remove_listener("response", document_headers)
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
        self.skipped_resources = {"image": 0, "media": 0, "font": 0}

    def route(self, route):
        request = route.request
        if self.stopped or not request_allowed(request, self.job):
            return route.abort()
        resource_type = getattr(request, "resource_type", "")
        if (request.method == "GET" and resource_type in self.skipped_resources
                and not request.is_navigation_request()):
            # Native inquiries depend on the site's scripts and API responses,
            # not rendered photos, audio/video or fonts. Keep documents, CSS,
            # JS, fetch/XHR and all permitted authentication traffic unchanged.
            self.skipped_resources[resource_type] += 1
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

    def log_resource_skips(self):
        try:
            print("Native inquiry resource skips: " + " ".join(
                kind + "=" + str(count) for kind, count in self.skipped_resources.items()
            ), flush=True)
        except Exception:
            pass  # Diagnostic output cannot alter a confirmed/refused outcome.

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


def inquiry_context(browser, data, cookies, proxy, report, *, prepared=False):
    """One fresh context, with the current locked session; never reused."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeout
    action = None
    try:
        print("Native inquiry stage: browser_started", flush=True)
        context = browser.new_context(locale="en-GB", accept_downloads=False, service_workers="block",
                                      **({"proxy": proxy} if prepared else {}))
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
        # A chat can time out after the inquiry POST. Tell the offer queue to
        # skip this pair permanently, never to re-open it as a startup retry.
        # Session changes, provider waits and refusals retain the existing hold.
        protected = False

        def observe_chat(response):
            nonlocal protected
            try:
                if (response.status in (401, 403, 429)
                        or any(key in response.headers for key in (
                            "retry-after", "www-authenticate", "cf-mitigated", "x-datadome"
                        ))
                        or (response.status >= 400 and (
                            response.request.is_navigation_request()
                            or response.request.method == "POST"
                            or response.url == INQUIRY_URL
                        ))):
                    protected = True
            except Exception:
                protected = True

        page.on("response", observe_chat)
        try:
            with measured("inquiry_response"):
                cid = action.open(page)
        except PlaywrightTimeout:
            if (protected or action.refresh_started or not action.started
                    or action.stopped or startup_errors):
                raise
            action.stopped = True
            report(408, {"error": "conversation_timeout"})
            return
        returned = [c for c in context.cookies() if c["name"] in COOKIE_NAMES]
        report(200, {"conversation_id": cid, "cookies": returned})
    except InquiryPostRefused:
        report(403, {"error": "vinted_refused", "stage": "inquiry_post"})
    except VintedRefused:
        report(403, {"error": "vinted_refused"})
    finally:
        if action is not None:
            action.log_resource_skips()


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
            with measured("chromium_launch"):
                browser = pw.chromium.launch(
                    headless=True, channel="chromium", chromium_sandbox=False, proxy=proxy, timeout=30000,
                    env=browser_environment(),
                )
        except PlaywrightTimeout:
            print("Native inquiry startup timeout: stage=launch", flush=True)
            report(503, {"error": "browser_not_started"})
            return
        try:
            inquiry_context(browser, data, cookies, proxy, report)
        finally:
            print("Native inquiry stage: browser_closing", flush=True)
            with measured("chromium_close"):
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


def prepared_child(pipe):
    """Launch without a context, cookies, proxy or marketplace navigation.

    The parent supplies exactly one session only after the caller has acquired
    its account lock. This process then dies; no authenticated browser is cached.
    """
    os.setsid()
    os.environ.pop("MSJ_BROWSER_TOKEN", None)
    from playwright.sync_api import sync_playwright
    try:
        def report(code, result):
            pipe.send_bytes(json.dumps([code, result], separators=(",", ":")).encode())
        with sync_playwright() as pw:
            with measured("chromium_prepare_launch"):
                browser = pw.chromium.launch(
                    headless=True, channel="chromium", chromium_sandbox=False,
                    timeout=30000, env=browser_environment(),
                )
            try:
                report(200, {"ready": True})
                if not pipe.poll(PREPARED_TTL):
                    return
                data = json.loads(pipe.recv_bytes(65536))
                cookies, proxy = validate(data)
                inquiry_context(browser, data, cookies, proxy, report, prepared=True)
            finally:
                browser.close()
    except Exception as exc:
        print("Prepared browser stopped: error_type=" + type(exc).__name__, flush=True)
    finally:
        pipe.close()


class PreparedBrowser:
    def __init__(self):
        ctx = multiprocessing.get_context("spawn")
        self.pipe, child_pipe = ctx.Pipe(duplex=True)
        self.child = ctx.Process(target=prepared_child, args=(child_pipe,))
        self.marker = secrets.token_urlsafe(32)
        self.ready_at = 0
        self.consumed = False
        self.closed_exitcode = None
        try:
            self.child.start()
            child_pipe.close()
            if not self.pipe.poll(35):
                raise TimeoutError("browser_prepare_deadline")
            if json.loads(self.pipe.recv_bytes(1024)) != [200, {"ready": True}]:
                raise ValueError("browser_not_ready")
            self.ready_at = time.monotonic()
        except Exception:
            self.close()
            raise
        finally:
            child_pipe.close()

    def ready(self, *, minimum_remaining=0):
        age = time.monotonic() - self.ready_at
        return (not self.consumed and self.child is not None and self.child.is_alive()
                and 0 <= age < PREPARED_TTL - 1
                and age + minimum_remaining <= PREPARED_TTL - 1)

    def run(self, data):
        if not self.ready():
            return 503, {"error": "browser_not_started"}
        # Mark consumed BEFORE sending cookies. Every later failure is unknown,
        # never a safe startup retry, and this process can never accept a replay.
        self.consumed = True
        self.pipe.send_bytes(json.dumps(data, separators=(",", ":")).encode())
        if not self.pipe.poll(65):
            raise TimeoutError("browser_inquiry_deadline")
        return tuple(json.loads(self.pipe.recv_bytes(65536)))

    def close(self):
        self.pipe.close()
        child = self.child
        if child is None:
            return
        if child.pid is not None:
            # A confirmed result has already been received. Stop the complete
            # disposable process group promptly, including stalled close().
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                if child.is_alive():
                    child.kill()
            child.join(timeout=2)
            if child.is_alive():
                raise TimeoutError("browser_cleanup_deadline")
            self.closed_exitcode = child.exitcode
        child.close()
        self.child = None


def discard_prepared():
    global PREPARED
    prepared, PREPARED = PREPARED, None
    if prepared is not None:
        prepared.close()


def expire_prepared(prepared):
    # The child also has its own wait deadline. This timer bounds parent state
    # and catches a Chromium shutdown which stalls after the idle timeout.
    with LOCK:
        if PREPARED is prepared:
            discard_prepared()


def prepare_browser():
    global PREPARED
    # A scan-only offer turn may leave this blank child unused. Do not hand a
    # later turn its nearly expired token: Home handoff and locked identity/
    # listing checks still need time before the inquiry can start. Replace the
    # blank child rather than extending its original timer or child deadline.
    if PREPARED is not None and PREPARED.ready(minimum_remaining=PREPARED_REUSE_RESERVE):
        return 200, {"ready": True, "preparation_id": PREPARED.marker}
    discard_prepared()
    PREPARED = PreparedBrowser()
    expiry = threading.Timer(PREPARED_TTL, expire_prepared, args=(PREPARED,))
    expiry.daemon = True
    expiry.start()
    return 200, {"ready": True, "preparation_id": PREPARED.marker}


def run_prepared(marker, data):
    global PREPARED
    if PREPARED is None or not hmac.compare_digest(marker, PREPARED.marker):
        return 503, {"error": "browser_not_started"}
    prepared, PREPARED = PREPARED, None
    try:
        return prepared.run(data)
    finally:
        prepared.close()


def check_preparation_on_start():
    """Opt-in deployment check of blank launch, IPC readiness and disposal.

    No context, proxy, account data or marketplace request is supplied. Normal
    starts incur no browser cost; a failed explicit check stops this deployment
    before it opens its listening socket.
    """
    if os.environ.get("MSJ_BROWSER_PREPARE_CHECK_ON_START") != "1":
        return False
    prepared = None
    with LOCK:
        try:
            code, result = prepare_browser()
            prepared = PREPARED
            if (code != 200 or prepared is None or not prepared.ready()
                    or result != {"ready": True, "preparation_id": prepared.marker}):
                raise RuntimeError("browser_startup_preparation_not_ready")
        finally:
            discard_prepared()
        if (PREPARED is not None or prepared.child is not None
                or type(prepared.closed_exitcode) is not int):
            raise RuntimeError("browser_startup_preparation_not_disposed")
    print("Private browser preparation startup check: ready=True child_exited=True slot_empty=True", flush=True)
    return True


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
        if self.path not in ("/preflight", "/prepare", "/inquiry"):
            self.reply(404, {"error": "unsupported"})
            return
        data = None
        if self.path == "/prepare" and self.headers.get("Content-Length", "0") != "0":
            self.reply(400, {"error": "invalid_input"})
            return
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
            marker = self.headers.get("X-MSJ-Preparation", "")
            if self.path == "/prepare":
                code, result = prepare_browser()
            elif self.path == "/inquiry" and marker:
                if not marker.isascii() or not 20 <= len(marker) <= 100:
                    code, result = 503, {"error": "browser_not_started"}
                else:
                    code, result = run_prepared(marker, data)
            else:
                # Rolling-deployment compatibility: older callers still get
                # the original disposable path, with never two Chromiums alive.
                discard_prepared()
                action = preflight if self.path == "/preflight" else inquiry
                code, result = run_browser(action, data)
        except Exception as exc:
            # Unknown outcomes are never retried or treated as confirmed.
            print("Native browser unconfirmed: error_type=" + type(exc).__name__, flush=True)
            if self.path in ("/preflight", "/prepare"):
                code, result = 503, {"ready": False}
            else:
                code, result = 422, {"error": "browser_action_not_confirmed"}
        finally:
            LOCK.release()
        self.reply(code, result)


if __name__ == "__main__":
    if len(os.environ.get("MSJ_BROWSER_TOKEN", "")) < 32:
        raise SystemExit("Missing private worker authentication")
    check_preparation_on_start()
    print("Private inquiry worker ready; one disposable browser at a time", flush=True)
    Server(("::", int(os.environ.get("PORT", "8080"))), Handler).serve_forever()
