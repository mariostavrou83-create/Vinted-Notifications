"""Read scoped listing details with bounded browser requests and optional solving.

The fast alert retains its catalogue photo while detail requests run separately.
Only a configured, supported security check allows one additional listing read.
"""

import re
import time
from contextlib import closing, contextmanager
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import unquote, urljoin, urlparse

import requests

from alert_images import safe_listing_photo
from listing_text import clean_description
from logger import get_logger
from saved_search_timing import PublicationTiming
from search_settings import connection
from vinted_http import NAVIGATION_HEADERS
from vinted_page_data import parse_page_data

logger = get_logger(__name__)
RETRY_STATES = {
    "cooldown",
    "access_limited",
    "network_error",
    "http_500",
    "http_502",
    "http_503",
    "http_504",
}


def retry_pending(details):
    return (
        details.get("description_state") in RETRY_STATES
        and not details.get("description")
        and details.get("listing_attempts", 0) < 3
        and time.time() < details.get("listing_retry_until", 0)
    )


def listing_url(value):
    if (
        not isinstance(value, str)
        or len(value) > 4096
        or re.search(r"[\x00-\x20\x7f]", value)
    ):
        return None
    try:
        parsed = urlparse(value)
    except ValueError:
        return None
    if (
        parsed.scheme == "https"
        and parsed.netloc in ("www.vinted.co.uk", "vinted.co.uk")
        and re.fullmatch(r"/items/[0-9]{1,20}(?:-[\w-]+)?/?", unquote(parsed.path))
    ):
        return "https://www.vinted.co.uk" + parsed.path
    return None


def photo_identity(url):
    # CDN hosts, size variants and signatures may differ for the same photo.
    path = urlparse(url).path
    match = re.match(r"/t/([^/]+)/", path)
    return match[1] if match else url


def distinct_photos(urls):
    seen, result = set(), []
    for url in urls:
        if safe_listing_photo(url):
            identity = photo_identity(url)
            if identity not in seen:
                seen.add(identity)
                result.append(url)
    return result[:4]


class GalleryParser(HTMLParser):
    VOID_TAGS = frozenset(
        {
            "area",
            "base",
            "br",
            "col",
            "embed",
            "hr",
            "img",
            "input",
            "link",
            "meta",
            "param",
            "source",
            "track",
            "wbr",
        }
    )
    HIDDEN_TAGS = frozenset(
        {"script", "style", "noscript", "iframe", "template", "button"}
    )

    def __init__(self):
        super().__init__()
        self.photos = {}
        self.stack = []
        self.descriptions = []

    @property
    def description(self):
        # The outer item-description can include controls and a collapsed copy.
        # Prefer the actual text anchor, while retaining the older outer markup.
        for testid in ("item-description-text", "item-description"):
            for candidate in self.descriptions:
                if candidate["done"] and candidate["testid"] == testid:
                    text = clean_description("".join(candidate["parts"]))
                    if text:
                        return text
        return ""

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        hidden = (
            bool(self.stack and self.stack[-1][1])
            or tag in self.HIDDEN_TAGS
            or "hidden" in attrs
            or attrs.get("aria-hidden", "").lower() == "true"
        )
        if not hidden and attrs.get("data-testid") in (
            "item-description",
            "item-description-text",
        ):
            self.descriptions.append(
                {
                    "testid": attrs["data-testid"],
                    "depth": len(self.stack) + 1,
                    "parts": [],
                    "done": tag in self.VOID_TAGS,
                }
            )
        if not hidden and tag in ("br", "p", "div", "li"):
            for candidate in self.descriptions:
                if not candidate["done"]:
                    candidate["parts"].append("\n")
        if tag not in self.VOID_TAGS:
            self.stack.append((tag, hidden))
        match = re.fullmatch(r"item-photo-(\d+)--img", attrs.get("data-testid", ""))
        if tag == "img" and match and safe_listing_photo(attrs.get("src")):
            index = int(match[1])
            if 1 <= index <= 20:
                self.photos.setdefault(index, attrs["src"])

    def handle_endtag(self, tag):
        if tag in self.VOID_TAGS:
            return
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                if not self.stack[-1][1] and tag in ("p", "div", "li"):
                    for candidate in self.descriptions:
                        if not candidate["done"]:
                            candidate["parts"].append("\n")
                del self.stack[index:]
                for candidate in self.descriptions:
                    if candidate["depth"] > len(self.stack):
                        candidate["done"] = True
                return

    def handle_data(self, value):
        if not self.stack or not self.stack[-1][1]:
            for candidate in self.descriptions:
                if not candidate["done"]:
                    candidate["parts"].append(value)


def parse_gallery(html):
    parser = GalleryParser()
    parser.feed(html)
    return distinct_photos([url for _, url in sorted(parser.photos.items())])


def parse_listing(html, url):
    url = listing_url(url)
    if not url or not isinstance(html, str) or len(html) > 4 * 1024 * 1024:
        return {"photos": [], "description": ""}
    parser = GalleryParser()
    parser.feed(html)
    item_id = re.match(r"/items/([0-9]+)", unquote(urlparse(url).path))[1]
    page = parse_page_data(html, item_id)
    return {
        "photos": distinct_photos(
            [url for _, url in sorted(parser.photos.items())] + page["photos"]
        ),
        "description": parser.description or page["description"],
    }


def _pause(seconds):
    with closing(connection()) as conn, conn:
        conn.execute(
            """INSERT INTO delivery_runtime VALUES ('vinted_gallery_after', ?)
            ON CONFLICT(key) DO UPDATE SET value=MAX(value,excluded.value)""",
            (time.time() + seconds,),
        )
        return conn.execute(
            "SELECT value FROM delivery_runtime WHERE key='vinted_gallery_after'"
        ).fetchone()[0]


def retry_delay(response):
    """Keep the shared five-minute minimum and honour a longer server pause."""
    value = response.headers.get("Retry-After")
    if not isinstance(value, str) or len(value) > 100:
        return 300
    value = value.strip()
    if re.fullmatch(r"[0-9]{1,10}", value):
        return max(300, int(value))
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is not None:
            return max(300, date.timestamp() - time.time())
    except (ValueError, TypeError, OverflowError):
        pass
    return 300


def challenge_html(html):
    return any(
        marker in html.lower()
        for marker in (
            "client challenge",
            "verify you are human",
            "captcha-delivery.com",
            "checking your browser",
        )
    )


def canonical_redirect(url, location):
    """Accept only a canonical UK item URL for this same numeric listing."""
    if (
        not isinstance(location, str)
        or len(location) > 4096
        or re.search(r"[\x00-\x20\x7f]", location)
    ):
        return None
    url = listing_url(url)
    if not url:
        return None
    try:
        destination = urljoin(url, location)
        parsed = urlparse(destination)
    except ValueError:
        return None
    # A canonical item redirect needs no query or fragment. This also excludes
    # authentication/challenge parameters without copying them into diagnostics.
    if parsed.query or parsed.fragment:
        return None
    target = listing_url(destination)
    if not target or target == url:
        return None
    old_id = re.match(r"/items/([0-9]+)", unquote(urlparse(url).path))[1]
    new_id = re.match(r"/items/([0-9]+)", unquote(urlparse(target).path))[1]
    return target if old_id == new_id else None


@contextmanager
def listing_client(client=None):
    """Borrow the supplied buyer client, or create a public browser client.

    Public reads keep saved account cookies separate, so an expired buyer cannot
    redirect otherwise public item pages into authentication. Both paths use the
    owner's configured fixed proxy and optional challenge service.
    """
    import vinted_buyer as buyer

    if client is not None:
        yield client
        return
    reader = buyer.Client()
    try:
        yield reader
    finally:
        reader.session.close()


@contextmanager
def listing_response(url, client=None):
    """Stream one HTML read; close the client only when this helper owns it."""
    import vinted_buyer as buyer

    url = listing_url(url)
    if not url:
        raise buyer.BuyerError("Unsupported Vinted listing URL.")
    with listing_client(client) as reader, reader.session.get(
        url,
        headers={
            **NAVIGATION_HEADERS,
            "Origin": None,
            "Content-Type": None,
            "Sec-Fetch-Site": "same-origin",
            "Referer": buyer.BASE + "/",
        },
        stream=True,
        timeout=(2, 4),
        allow_redirects=False,
    ) as response:
        yield response


def response_snapshot(response, body, url):
    """Expose only the bounded bytes already read to challenge classification."""
    snapshot = requests.Response()
    snapshot.status_code = response.status_code
    snapshot.headers.update(response.headers)
    snapshot.url = url
    snapshot.encoding = "utf-8"
    snapshot._content = body
    return snapshot


def bounded_body(response, started):
    """Return listing bytes, or a denied response prefix, within the read limits."""
    if response.status_code in (401, 403, 429):
        prefix = bytearray()
        try:
            for chunk in response.iter_content(8192):
                prefix.extend(chunk[: 65536 - len(prefix)])
                if len(prefix) >= 65536 or time.monotonic() - started > 6:
                    break
        except requests.RequestException:
            pass
        return bytes(prefix), "access_limited"
    if response.status_code != 200:
        return b"", "http_" + str(response.status_code)
    chunks, size = [], 0
    for chunk in response.iter_content(65536):
        size += len(chunk)
        if size > 4 * 1024 * 1024 or time.monotonic() - started > 6:
            return b"", "download_limit"
        chunks.append(chunk)
    return b"".join(chunks), "ready"


def fetch_listing(url, *, client=None, parser=parse_listing, timing=None):
    """Fetch bounded same-item HTML, optionally through a caller-owned client.

    The parser runs only after a successful, fully bounded HTML response. Extra
    parsed fields are returned to the caller and are not written to alert data.
    """
    import vinted_buyer as buyer

    empty = {"photos": [], "description": ""}
    url = listing_url(url)
    if not url:
        return dict(empty, state="invalid_url")
    with closing(connection()) as conn:
        paused = conn.execute(
            "SELECT value FROM delivery_runtime WHERE key='vinted_gallery_after'"
        ).fetchone()
    if paused and paused[0] > time.time():
        return dict(empty, state="cooldown", retry_after=paused[0])
    try:
        with listing_client(client) as reader:
            current_url = url
            canonical_used = False
            solver_used = False
            for attempt in range(3):
                # A solver wait does not consume the next listing's six-second
                # download budget. Both downloads still have independent caps.
                started = time.monotonic()
                wall_start = time.time() if timing is not None else None
                with listing_response(current_url, reader) as response:
                    # Retain only fixed diagnostics, never cookies or bodies.
                    logger.info("Vinted listing detail: http=%s", response.status_code)
                    body, state = bounded_body(response, started)
                    received = time.time() if timing is not None else None
                    snapshot = response_snapshot(response, body, current_url)
                if snapshot.status_code in (301, 302, 303, 307, 308):
                    canonical = canonical_redirect(
                        current_url, snapshot.headers.get("Location")
                    )
                    if (
                        attempt < 2
                        and not canonical_used
                        and canonical
                        and snapshot.status_code in (301, 302, 307, 308)
                    ):
                        canonical_used = True
                        current_url = canonical
                        continue
                    if buyer.redirect_reason(snapshot) != "security_challenge":
                        return dict(empty, state=state)
                if snapshot.status_code == 429:
                    retry_after = _pause(retry_delay(snapshot))
                    return dict(empty, state="access_limited", retry_after=retry_after)
                html = body.decode("utf-8", errors="replace")
                try:
                    challenge_data = snapshot.json()
                except (ValueError, RecursionError):
                    challenge_data = None
                challenge = (
                    buyer.redirect_reason(snapshot) == "security_challenge"
                    or challenge_html(html)
                    or buyer.security_challenge(snapshot, challenge_data)
                )
                if challenge:
                    if attempt < 2 and not solver_used:
                        solver_used = True
                        if reader.solve_challenge(snapshot, challenge_data):
                            continue
                    retry_after = _pause(retry_delay(snapshot))
                    return dict(empty, state="challenge", retry_after=retry_after)
                if state == "access_limited":
                    retry_after = _pause(retry_delay(snapshot))
                    return dict(empty, state=state, retry_after=retry_after)
                if state != "ready":
                    return dict(empty, state=state)
                data = parser(html, url)
                if not isinstance(data, dict):
                    return dict(empty, state="gallery_unavailable")
                if timing is not None:
                    timing.observe(html, snapshot.headers, wall_start, received)
                data = dict(empty, **data)
                return dict(
                    data,
                    state=(
                        "ready"
                        if data["photos"] or data["description"] or data.get("item")
                        else "gallery_unavailable"
                    ),
                )
    except requests.RequestException:
        return dict(empty, state="network_error")
    except (buyer.BuyerError, OSError):
        logger.info("Vinted listing detail: configuration_unavailable")
        return dict(empty, state="configuration_error")


def fetch_gallery(url, *, timing=None):
    data = fetch_listing(url, timing=timing)
    return data["photos"], data["state"]


def fetch_candidate_details(row):
    """Read public same-item seller text before registering an ambiguous hit.

    Reuse the existing bounded listing reader and its shared cooldown; no buyer
    login, checkout or payment operation is involved. Only identity-scoped page
    records can supply keyword evidence, never unrelated recommendations.
    """
    from shared_matching import description_text

    url = listing_url(row.get("url"))
    identity = str(row.get("item_id", ""))
    if not url or re.match(r"/items/([0-9]+)", urlparse(url).path)[1] != identity:
        return {}

    def parse_candidate(html, target):
        data = parse_page_data(html, identity, full_description=True)
        matching_text, complete = description_text(data["description"])
        return {
            "photos": data["photos"],
            "description": clean_description(matching_text),
            "keyword_description": matching_text,
            # A missing/unrecognised target record cannot prove a negative.
            "description_complete": bool(matching_text) and complete,
        }

    timing = PublicationTiming(identity)
    data = fetch_listing(url, parser=parse_candidate, timing=timing)
    ready = data.get("state") == "ready"
    if ready and timing.interval is not None:
        timing.log_candidate(logger, time.time())
    return dict(data, available=ready, description_checked=ready, gallery_checked=ready)


async def resolve(row, details, *, persist=True, include_description=False):
    """Called only after the initial notification, or for an explicit preview.

    Cache the result with the queued snapshot so an edit retry cannot repeatedly
    hit the listing page. Nothing touches catalogue polling or its request budget.
    """
    import asyncio
    import json

    retry = include_description and retry_pending(details)
    if retry and time.time() < details.get("listing_retry_after", 0):
        return details.get("photos", [])
    if (
        not retry
        and details.get("gallery_checked")
        and (not include_description or details.get("description_checked"))
    ):
        return details.get("photos", [])
    existing = distinct_photos(details.get("photos", []))
    timing = PublicationTiming.for_alert(row, details) if persist else None
    if include_description and (
        not details.get("description")
        or (len(existing) < 4 and not details.get("gallery_checked"))
    ):
        data = await asyncio.to_thread(fetch_listing, row["url"], timing=timing)
        photos, state = distinct_photos(data["photos"] + existing), data["state"]
        now = time.time()
        details.setdefault("listing_retry_until", now + 900)
        details["listing_attempts"] = details.get("listing_attempts", 0) + (
            state != "cooldown"
        )
        details["listing_retry_after"] = max(
            now + 1,
            data.get(
                "retry_after",
                now + (300 if state in {"cooldown", "access_limited"} else 30),
            ),
        )
        details.update(
            description=data["description"] or details.get("description", ""),
            description_checked=True,
            description_state=state,
        )
    elif len(existing) == 4 or include_description:
        photos, state = existing, "catalogue"
        if include_description:
            details["description_checked"] = True
    else:
        gallery, state = await asyncio.to_thread(fetch_gallery, row["url"], timing=timing)
        photos = distinct_photos(gallery + existing)
    if timing is not None and state != "catalogue":
        timing.log(logger)
    details.update(photos=photos, gallery_checked=True, gallery_state=state)
    if persist:
        with closing(connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_alert_details SET payload=? WHERE item_id=?",
                (json.dumps(details, ensure_ascii=False), row["item_id"]),
            )
    logger.info(
        "Vinted gallery item=%s photos=%s source=%s description_chars=%s",
        row["item_id"],
        len(photos),
        state,
        len(details.get("description", "")),
    )
    return photos
