"""Seller offer inquiries using Vinted's current messaging service."""

import logging
import re
import time
from contextlib import closing

from search_settings import connection
from vinted_accounts import seller_table

logger = logging.getLogger(__name__)

# Only protocol/business words may leave an error response. Names, messages,
# URLs, cookies and arbitrary identifiers are never included in diagnostics.
_ERROR_WORDS = frozenset("""
access account action active actor already allowed anonymous are as at banned be
because been belong belongs blocked bot buyer by can cannot cant challenge chat
check closed code conflict connected consent conversation conversations could
country create created creating creation csrf current deleted denied disabled do
does eligible enabled error exceeded expired failed failure favourite favorite
feature forbidden from have has in inactive inquiry inquiries invalid is item
items limit limited locked login marketplace member message messages messaging
missing must no not of on only operation own owner ownership paid participant
participants payment permission private profile purchase rate read receiver
recipient rejected request required restricted restriction role same security
seller sender sending sent session should some state status suspended that the
their them this to token transaction unauthorized unavailable unsupported user
users valid verification verified was with without you your yourself
""".split())


def failure_evidence(payload):
    def words(value):
        if not isinstance(value, str):
            return "missing"
        # Split enum labels and CamelCase without emitting unrecognised text.
        value = re.sub(r"([a-z])([A-Z])", r"\1 \2", value[:1024]).lower()
        return " ".join(word if word in _ERROR_WORDS else "?"
                        for word in re.findall(r"[a-z]+", value)[:60]) or "empty"
    if not isinstance(payload, dict):
        return {"code": "missing", "message": "missing"}
    return {key: words(payload.get(key)) for key in ("code", "message")}


def log_failure(payload, status):
    detail = failure_evidence(payload)
    logger.info("Vinted inquiry refusal: http=%s code_words=%s message_words=%s",
                status, detail["code"], detail["message"])


def conversation_id(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    value = str(value)
    return value if re.fullmatch(
        r"(?:[0-9]{1,24}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", value
    ) else None


def checked_inquiry(payload, expected_id, job):
    from vinted_offers import OfferCheck, identifier

    if not isinstance(payload, dict):
        raise OfferCheck("shape", pause=True)
    data = payload.get("data")
    participants = payload.get("opposite_users")
    messages = payload.get("messages")
    logger.info(
        "Vinted offers inquiry format: id=%s type=%s data_fields=%s participants=%s messages=%s",
        conversation_id(payload.get("id")) == expected_id,
        payload.get("conversation_type") if payload.get("conversation_type") in ("inquiry", "order") else "other",
        ",".join(sorted(data)) if isinstance(data, dict) else "missing",
        len(participants) if isinstance(participants, list) else "missing",
        len(messages) if isinstance(messages, list) else "missing",
    )
    if conversation_id(payload.get("id")) != expected_id:
        raise OfferCheck("recipient", pause=True)
    if payload.get("conversation_type") == "order":
        raise OfferCheck("closed_conversation")
    if payload.get("conversation_type") != "inquiry" or not isinstance(data, dict):
        raise OfferCheck("shape", pause=True)
    items = data.get("items")
    if not (isinstance(participants, list) and len(participants) == 1
            and isinstance(participants[0], dict)
            and isinstance(participants[0].get("data"), dict)
            and identifier(participants[0]["data"].get("id")) == job["recipient_id"]
            and data.get("current_user_side") == "seller"
            and isinstance(items, list) and len(items) == 1
            and isinstance(items[0], dict)
            and identifier(items[0].get("inventory_item_id")) == job["item_id"]):
        raise OfferCheck("recipient", pause=True)
    if items[0].get("is_deleted") is not False or payload.get("allow_reply") is not True:
        raise OfferCheck("closed_conversation")
    transaction_id = identifier(data.get("transaction_id"))
    if not transaction_id or not isinstance(messages, list):
        raise OfferCheck("shape", pause=True)
    pagination = payload.get("pagination", {})
    if not isinstance(pagination, dict):
        raise OfferCheck("shape", pause=True)
    if (pagination.get("has_next") or pagination.get("has_previous")
            or pagination.get("next_cursor") or pagination.get("previous_cursor")):
        raise OfferCheck("incomplete_history")
    for message in messages:
        content = message.get("data") if isinstance(message, dict) else None
        if not isinstance(content, dict):
            raise OfferCheck("shape", pause=True)
        kind = content.get("entity_type")
        if kind in ("offer_message", "offer_request_message"):
            raise OfferCheck("existing_offer")
        if kind not in ("message", "portal_message", "status_message", "action_message"):
            # Native action messages have their own template instead of entity_type.
            if not (message.get("message_type") == "action_message" and isinstance(content.get("template"), dict)):
                raise OfferCheck("shape", pause=True)
    return expected_id, transaction_id


def recover_obsolete_inquiries_once(now=None):
    """Recheck only legacy conversation-404 skips that never attempted a send."""
    from vinted_offers import history_cutoff

    now = time.time() if now is None else now
    marker = "offer_messaging_inquiry_recheck_v1"
    with closing(connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM parameters WHERE key=?", (marker,)).fetchone():
            return 0
        config = conn.execute("SELECT * FROM vinted_offer_settings WHERE id=1").fetchone()
        account = conn.execute(f"SELECT user_id,session FROM {seller_table('vinted_buyer')} WHERE id=1").fetchone()
        if not (config and config["mode"] in ("live", "preview") and account
                and account["session"] and str(account["user_id"]) == config["account_id"]):
            return 0
        if conn.execute("SELECT 1 FROM vinted_offer_jobs WHERE account_id=? AND status IN ('sending','uncertain') LIMIT 1",
                        (config["account_id"],)).fetchone():
            return 0
        jobs = conn.execute(
            "SELECT id FROM vinted_offer_jobs WHERE account_id=? AND status='skipped' "
            "AND reason='closed_conversation' AND conversation_id IS NULL AND transaction_id IS NULL "
            "AND offer_id IS NULL AND sent_at IS NULL AND liked_at>=? "
            "AND NOT EXISTS (SELECT 1 FROM vinted_offer_events e WHERE e.job_id=vinted_offer_jobs.id AND e.action='sending')",
            (config["account_id"], history_cutoff(dict(config), now)),
        ).fetchall()
        for job in jobs:
            conn.execute("UPDATE vinted_offer_jobs SET status='queued',reason='',lease_until=0 WHERE id=?", (job["id"],))
            conn.execute("INSERT INTO vinted_offer_events(happened,action,reason,job_id) VALUES (?,'inquiry_recheck','conversation_service_updated',?)",
                         (now, job["id"]))
        conn.execute("INSERT INTO parameters(key,value) VALUES (?,?)", (marker, "applied"))
    return len(jobs)
