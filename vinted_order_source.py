"""Read the connected account's normal Vinted orders page."""

import logging
import re
from urllib.parse import urlsplit

import requests
from lxml import html

import vinted_buyer as buyer
from vinted_buyer_priority import yield_to_purchase
from vinted_page_data import MAX_HTML, _page_records

logger = logging.getLogger(__name__)
ORDER_PAGE = "/my_orders"
CONVERSATION_ID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
CONVERSATION_PATH = "/messaging/main/conversations/"


def order_page(client):
    yield_to_purchase()
    headers = {**buyer.NAVIGATION_HEADERS, "Content-Type": None, "Origin": None,
               "Sec-Fetch-Site": "same-origin", "Referer": buyer.BASE + "/"}
    with client.accepted_response_cookies("request"):
        try:
            response = client.session.get(buyer.BASE + ORDER_PAGE, headers=headers,
                                          timeout=(4, 12), allow_redirects=False)
        except requests.RequestException:
            raise buyer.BuyerError(buyer.AUTH_REASONS["network"], reason="network") from None
        data = buyer.homepage_data(response)
        if response.status_code != 200 or buyer.security_challenge(response, data):
            raise buyer.response_error(response, data, "request")
        client.update_tokens(response, {})
    client.persist_session()
    if len(response.content) > MAX_HTML or "text/html" not in response.headers.get("Content-Type", "").lower():
        raise ValueError("The Vinted order page was not readable.")
    return response.text


def conversation_link(href):
    if not isinstance(href, str):
        return None
    try:
        url = urlsplit(href)
    except ValueError:
        return None
    if url.netloc and (url.scheme != "https" or url.netloc != "www.vinted.co.uk"):
        return None
    if url.scheme and not url.netloc:
        return None
    match = re.fullmatch(rf"/inbox/({CONVERSATION_ID})/?", url.path)
    return match[1] if match else None


def inspect_order_source(client, unavailable_side):
    """One read-only inspection. Emit only field names, counts and public asset names."""
    other = "sold" if unavailable_side == "buyer" else "purchased"
    yield_to_purchase()
    try:
        legacy = client.request("GET", f"/api/v2/my_orders?type={other}&status=all&page=1&per_page=20")
    except buyer.BuyerError as exc:
        logger.info("Vinted order source inspection: other_tab=%s http=%s", other, exc.status)
        if exc.status not in (404, 410):
            raise
    else:
        rows = legacy.get("my_orders") if isinstance(legacy, dict) else None
        logger.info("Vinted order source inspection: other_tab=%s rows=%s", other, len(rows) if isinstance(rows, list) else "unknown")

    raw = order_page(client)
    document = html.fromstring(raw)
    cards = document.xpath('//*[@data-testid="my-orders-item"]')
    conversations = list(dict.fromkeys(cid for href in document.xpath('//a/@href') if (cid := conversation_link(href))))
    assets = []
    for source in document.xpath('//script/@src'):
        match = re.fullmatch(r"https://marketplace-web-assets\.vinted\.com/_next/static/chunks/([a-zA-Z0-9_~.-]{1,90}\.js)", source)
        if match:
            assets.append(match[1])

    fields = {"myOrders", "my_orders", "orders", "orderList", "orderItems", "date", "createdAt",
              "created_at", "conversationId", "conversation_id", "transactionId", "transaction_id",
              "transactionUserStatus", "transaction_user_status", "statusTitle", "status_title",
              "pagination", "totalPages", "pageInfo", "endCursor", "nextPage", "hasNextPage",
              "escrow_order_id", "escrowOrderId", "buyer_id", "seller_id", "user_side", "debit_processed_at"}
    roots, _, _ = _page_records(raw)
    nodes, found = list(roots), set()
    for _ in range(12000):
        if not nodes:
            break
        node = nodes.pop()
        if isinstance(node, dict):
            found.update(fields.intersection(node))
            nodes.extend(node.values())
        elif isinstance(node, list):
            nodes.extend(node)
    logger.info("Vinted order source inspection: page_http=200 cards=%s conversations=%s fields=%s assets=%s",
                len(cards), len(conversations), ",".join(sorted(found)) or "none", ",".join(dict.fromkeys(assets))[:2400] or "none")

    card_conversation = next((cid for card in cards for href in [card.get("href"), *card.xpath('.//a/@href')]
                              if (cid := conversation_link(href))), None)
    if card_conversation:
        yield_to_purchase()
        conversation = client.request("GET", CONVERSATION_PATH + card_conversation)
        if isinstance(conversation, dict):
            fields |= {"id", "allow_reply", "messages", "opposite_users", "transaction", "shipment", "status", "conversation"}
            nested = conversation.get("transaction")
            logger.info("Vinted order conversation inspection: fields=%s transaction_fields=%s",
                        ",".join(sorted(fields.intersection(conversation))),
                        ",".join(sorted(fields.intersection(nested))) if isinstance(nested, dict) else "none")
