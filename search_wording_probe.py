"""Count what Vinted returns for candidate wording before any search uses it.

MSJ_WORDING_PROBE holds a private JSON list of [brand IDs, category IDs, price,
wording]. It runs once per startup in the parent, before search workers exist,
so it shares no request budget with them: one check per route every half second,
the measured safe rate. Only counts are logged: results, titles with the word,
and both again for the last day or so. Nothing is saved or alerted.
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
PER_ROUTE = 15  # About eight seconds.
DAY_OF_IDS = 10_000_000  # Vinted item numbers rose by this much from 26 to 27 December.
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


def _route(proxy, rows, client_factory, sleep, found):
    client = client_factory(proxy)
    try:
        for row in rows:
            started = time.monotonic()
            items = _items(client, search_url(*row))
            word = str(row[3]).casefold()
            found.append((row, [(int(i.get("id") or 0), bool(word) and word in str(i.get("title", "")).casefold())
                                for i in items]))
            sleep(max(0, SPACING - (time.monotonic() - started)))
    finally:
        client.close()


def _report(found):
    newest = max((number for _, items in found for number, _ in items), default=0)
    for row, items in found:
        recent = [titled for number, titled in items if number > newest - DAY_OF_IDS]
        counts = [len(items), sum(titled for _, titled in items), len(recent), sum(recent)]
        logger.info("Wording probe: %s", json.dumps([*row, *counts], ensure_ascii=False))


def startup(*, client_factory=FixedGuestRequester, sleep=time.sleep):
    raw = os.environ.get(SETTING)
    if not raw:
        return
    try:
        rows = json.loads(raw)
        routes = parse_routes(os.environ[ENVIRONMENT_KEY])
        if (not isinstance(rows, list) or not 1 <= len(rows) <= PER_ROUTE * len(routes)
                or any(not isinstance(r, list) or len(r) != 4 for r in rows)):
            raise ValueError
        found = []
        with ThreadPoolExecutor(len(routes)) as pool:
            jobs = [pool.submit(_route, route.proxy, rows[i::len(routes)], client_factory, sleep, found)
                    for i, route in enumerate(routes)]
        _report(found)
        for job in jobs:
            # The first refusal or failure ends that route's probe. No retries.
            if job.exception():
                logger.warning("Wording probe stopped on one route: %s", type(job.exception()).__name__)
    except Exception as exc:  # noqa: BLE001 -- an optional report must never stop monitoring
        logger.warning("Wording probe not run: %s", type(exc).__name__)
