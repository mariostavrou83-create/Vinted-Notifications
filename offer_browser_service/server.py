"""Private, disposable native-UI inquiry worker. Never submits offers/messages.

Run in a separate non-root Railway container with no app secrets, database,
volume or public domain. The container is the isolation boundary: Chromium's
nested namespace sandbox is unavailable in this runtime. Browser processes
receive only OS environment variables, not the broker authentication token.
"""
import hmac
import ipaddress
import json
import os
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

ID = re.compile(r"[1-9][0-9]{0,23}\Z")
CHAT = re.compile(r"/inbox/([0-9]{1,24}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\Z")
COOKIE_NAMES = {"access_token_web", "refresh_token_web", "anon_id", "csrf_token", "datadome"}
LOCK = threading.Lock()


def browser_environment():
    return {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": "/tmp", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
            "DISPLAY": os.environ.get("DISPLAY", ""),
            "XAUTHORITY": os.environ.get("XAUTHORITY", "")}


class VintedRefused(Exception):
    pass


def open_page(page, url, stage):
    response = page.goto(url, wait_until="domcontentloaded", timeout=20000)
    status = response.status if response else 0
    print("Native inquiry page: stage=" + stage + " http=" + str(status), flush=True)
    if status == 403:
        # Diagnose the refusal using fixed booleans only. Never log page text,
        # challenge parameters, headers, cookies or authentication material.
        body = response.text().lower()
        print("Native inquiry refusal type: " + ",".join(label + "=" + str(marker in body)
              for label, marker in (("browser_check", "captcha-delivery.com"),
                                    ("datadome", "datadome"),
                                    ("cloudflare", "cloudflare"),
                                    ("access_denied", "access denied"),
                                    ("proxy", "proxy"), ("forbidden", "forbidden"),
                                    ("robots", "robots_denied"), ("unauthorized", "unauthorized"))), flush=True)
        media = response.headers.get("content-type", "").split(";", 1)[0].lower()
        print("Native inquiry refusal media: " + (media if media in {"text/html", "text/plain", "application/json"} else "other"), flush=True)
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
        if host == "api.vinted.co.uk" and p.path == "/messaging/main/inquiries" and not p.query:
            return json.loads(body or "null") == {"item_ids": [job["item_id"]], "receiver_id": job["recipient_id"]}
        return host == "www.vinted.co.uk" and p.path == "/web/api/auth/refresh" and not p.query and not body
    except (ValueError, TypeError):
        return False


def inquiry(data):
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
        browser = pw.chromium.launch(
            headless=True, channel="chromium", chromium_sandbox=False, proxy=proxy, timeout=30000,
            env=browser_environment(),
        )
        try:
            print("Native inquiry stage: browser_started", flush=True)
            context = browser.new_context(locale="en-GB", accept_downloads=False, service_workers="block")
            context.add_cookies(cookies)
            writes = 0
            def route(request_route):
                nonlocal writes
                r = request_route.request
                if not request_allowed(r, data):
                    request_route.abort()
                    return
                if r.method == "POST" and urlsplit(r.url).path == "/messaging/main/inquiries":
                    writes += 1
                    if writes > 1:
                        request_route.abort()
                        return
                request_route.continue_()
            context.route("**/*", route)
            context.route_web_socket("**/*", lambda ws: ws.close())
            page = context.new_page()
            def observe_response(response):
                p = urlsplit(response.url)
                if p.hostname == "api.vinted.co.uk" and p.path == "/messaging/main/inquiries":
                    print("Native inquiry API response: http=" + str(response.status), flush=True)
            page.on("response", observe_response)
            context.on("page", lambda opened: opened.close() if opened is not page else None)
            page.set_default_timeout(5000)
            # Use the site's normal entry page before opening the conversation,
            # allowing its ordinary first-party session initialization to run.
            open_page(page, "https://www.vinted.co.uk/", "homepage")
            open_page(page, "https://www.vinted.co.uk/inbox/want_it?receiver_id=" + data["recipient_id"] + "&item_id=" + data["item_id"], "conversation")
            page.wait_for_url(re.compile(r"https://www\.vinted\.co\.uk/inbox/(?:[0-9]{1,24}|[0-9a-f-]{36})$"), timeout=25000)
            match = CHAT.fullmatch(urlsplit(page.url).path)
            print("Native inquiry stage: conversation_loaded", flush=True)
            if not match:
                raise ValueError("conversation")
            main = page.get_by_role("main")
            main.locator('a[href="/items/' + data["item_id"] + '"]').first.wait_for(state="visible")
            main.locator('a[href="/member/' + data["recipient_id"] + '"]').first.wait_for(state="visible")
            # No button is clicked. In particular, /offers and /replies POSTs
            # are denied above. MSJ verifies the resulting conversation again.
            returned = [c for c in context.cookies() if c["name"] in COOKIE_NAMES]
            return {"conversation_id": match[1], "cookies": returned}
        except Exception as exc:
            print("Native inquiry interrupted before cleanup: error_type=" + type(exc).__name__, flush=True)
            if 'page' in locals():
                path = urlsplit(page.url).path
                location = "conversation" if CHAT.fullmatch(path) else "new_conversation" if path == "/inbox/want_it" else "login" if "login" in path else "other"
                print("Native inquiry final page: location=" + location + " inquiry_requests=" + str(writes), flush=True)
            raise
        finally:
            print("Native inquiry stage: browser_closing", flush=True)
            browser.close()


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
        if self.path == "/preflight":
            if not LOCK.acquire(blocking=False):
                self.reply(409, {"error": "busy"})
                return
            try:
                from playwright.sync_api import sync_playwright
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True, channel="chromium", chromium_sandbox=False, timeout=30000,
                        env=browser_environment())
                    try:
                        page = browser.new_page()
                        page.goto("about:blank")
                        self.reply(200, {"ready": True})
                    finally:
                        browser.close()
            except Exception:
                self.reply(503, {"ready": False})
            finally:
                LOCK.release()
            return
        if self.path != "/inquiry":
            self.reply(404, {"error": "unsupported"})
            return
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
            self.reply(200, inquiry(data))
            print("Native inquiry completed; no offer or message submitted", flush=True)
        except VintedRefused:
            print("Native inquiry refused by Vinted: http=403; no offer submitted", flush=True)
            self.reply(403, {"error": "vinted_refused"})
        except Exception as exc:
            # Includes login/challenge/timeout: no retries or hidden fallbacks.
            print("Native inquiry stopped; no offer or message submitted; error_type=" + type(exc).__name__, flush=True)
            detail = str(exc).lower()
            print("Native inquiry failure flags: " + ",".join(label + "=" + str(term in detail)
                  for label, term in (("launch", "browser_type.launch"), ("navigation", "page.goto"),
                    ("conversation_wait", "wait_for_url"), ("proxy", "err_proxy"),
                    ("tunnel", "err_tunnel"), ("closed", "has been closed"),
                    ("sandbox", "no usable sandbox"), ("memory", "out of memory"))), flush=True)
            self.reply(422, {"error": "browser_action_not_confirmed"})
        finally:
            LOCK.release()


if __name__ == "__main__":
    if len(os.environ.get("MSJ_BROWSER_TOKEN", "")) < 32:
        raise SystemExit("Missing private worker authentication")
    print("Private inquiry worker ready; one disposable browser at a time", flush=True)
    Server(("::", int(os.environ.get("PORT", "8080"))), Handler).serve_forever()
