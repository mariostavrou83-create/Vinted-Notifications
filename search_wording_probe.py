"""Count what Vinted returns for candidate wording before any search uses it.

MSJ_WORDING_PROBE holds a private JSON list of [brand IDs, category IDs, price,
wording]. It runs once per startup in the parent, before search workers exist,
so it shares no request budget with them: one check per route every half second,
the measured safe rate. Only counts are logged. Nothing is saved or alerted.
"""

import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode

from fixed_catalogue_requester import FixedGuestRequester
from search_proxy_routes import ENVIRONMENT_KEY, parse_routes

SETTING = "MSJ_WORDING_PROBE"
LIMIT = 75  # At most 15 checks and about eight seconds per route.
SPACING = 0.5
logger = logging.getLogger(__name__)


def search_url(brands, categories, price, wording):
    params = [("brand_ids[]", v) for v in str(brands).split(",") if v]
    params += [("catalog[]", v) for v in str(categories).split(",") if v]
    params += [("size_ids[]", v) for v in ("2", "3", "4")]
    params += [("currency", "GBP"), ("order", "newest_first")]
    if price:
        params.append(("price_to", str(price)))
    if wording:
        params.append(("search_text", wording))
    return "https://www.vinted.co.uk/catalog?" + urlencode(params)


def _items(client, url):
    from pyVintedVN.items.items import Items  # Reads the database when imported.

    return Items(client).search(url, nbr_items=96, json=True)


def _route(proxy, rows, client_factory, sleep):
    client = client_factory(proxy)
    try:
        for row in rows:
            started = time.monotonic()
            items = _items(client, search_url(*row))
            word = str(row[3]).casefold()
            titled = sum(word in str(i.get("title", "")).casefold() for i in items) if word else 0
            logger.info("Wording probe: %s", json.dumps([*row, len(items), titled], ensure_ascii=False))
            sleep(max(0, SPACING - (time.monotonic() - started)))
    finally:
        client.close()


def startup(*, client_factory=FixedGuestRequester, sleep=time.sleep):
    raw = os.environ.get(SETTING)
    if not raw:
        return
    try:
        rows = json.loads(raw)
        if (not isinstance(rows, list) or not 1 <= len(rows) <= LIMIT
                or any(not isinstance(r, list) or len(r) != 4 for r in rows)):
            raise ValueError
        routes = parse_routes(os.environ[ENVIRONMENT_KEY])
        with ThreadPoolExecutor(len(routes)) as pool:
            jobs = [pool.submit(_route, route.proxy, rows[i::len(routes)], client_factory, sleep)
                    for i, route in enumerate(routes)]
        for job in jobs:
            # The first refusal or failure ends that route's probe. No retries.
            if job.exception():
                logger.warning("Wording probe stopped on one route: %s", type(job.exception()).__name__)
    except Exception as exc:  # noqa: BLE001 -- an optional report must never stop monitoring
        logger.warning("Wording probe not run: %s", type(exc).__name__)
