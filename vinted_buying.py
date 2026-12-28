"""User-tapped purchases with price limits and persistent payment idempotency."""

import asyncio
import fcntl
import json
import math
import os
import re
import time
from contextlib import closing, contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from telegram import InlineKeyboardButton, LinkPreviewOptions
from telegram.error import BadRequest, TelegramError

import db
import vinted_autobuy
import vinted_budget
import vinted_buyer as buyer
import vinted_pickup_policy as pickup_policy
from logger import get_logger
from search_settings import connection
from vinted_accounts import account_table
from vinted_progress import bind_progress, report
from vinted_purchase_control import (
    STOPPED,
    checkpoint,
    payment_gate,
)
from vinted_purchase_control import (
    current as purchase_control,
)
from vinted_timing import timed_operation

logger = get_logger(__name__)


def cents(value):
    if (
        not isinstance(value, dict)
        or value.get("currency_code", value.get("currency")) != "GBP"
    ):
        raise buyer.BuyerError("Autobuy stopped: Vinted did not confirm a GBP price.")
    try:
        amount = Decimal(str(value.get("amount", value.get("value"))))
        if (
            not amount.is_finite()
            or not 0 <= amount <= 1000000
            or amount.as_tuple().exponent < -2
        ):
            raise ValueError
        return int(amount * 100)
    except (InvalidOperation, ValueError, TypeError):
        raise buyer.BuyerError(
            "Autobuy stopped: the checkout price could not be verified."
        ) from None


def alert_item_price(row):
    return cents({"amount": row["price"], "currency_code": row["currency"]})


@contextmanager
def _purchase_slot():
    """Keep a live checkout from being reclaimed under a different role."""
    # Same-role taps already queue on the session lock. During an account
    # switch, the two roles have different locks but share the payment ledger.
    path = Path(db.DB_PATH).resolve().parent / "vinted-purchase.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise buyer.BuyerError(
                "Another purchase is still running. Check its status first.",
                reason="busy",
            ) from None
        yield
    finally:
        os.close(fd)


def _verify_payment_settings(conn, buyer_id, preferences, browser_info):
    """Check the selected buyer in the transaction that authorises payment."""
    table = account_table("vinted_buyer")
    if table != vinted_autobuy.table(conn) or (
        vinted_autobuy.selected() and vinted_autobuy.require_match(conn) != buyer_id
    ):
        raise buyer.BuyerError("Your selected buyer account changed before payment.")
    row = conn.execute(
        f"SELECT pickup_mode,preferred_card_last4,browser_info FROM {table} "
        "WHERE id=1 AND user_id=? AND enabled=1 AND length(session)>0 AND verified_at>0",
        (buyer_id,),
    ).fetchone()
    if (
        not row
        or choice_preferences(row) != preferences
        or json.loads(row["browser_info"]) != browser_info
    ):
        raise buyer.BuyerError("Your buyer account or preferences changed before payment.")


def record(
    item_id,
    state,
    message,
    *,
    checkout_id=None,
    total=None,
    action_url=None,
    buyer_id=None,
    transaction_id=None,
    watch=None,
    payment_settings=None,
):
    with closing(connection()) as conn, conn:
        if payment_settings is not None:
            conn.execute("BEGIN IMMEDIATE")
            _verify_payment_settings(conn, buyer_id, *payment_settings)
        conn.execute(
            "UPDATE vinted_buy_attempts SET state=?,message=?,checkout_id=COALESCE(?,checkout_id),total=COALESCE(?,total),action_url=?,buyer_id=COALESCE(?,buyer_id),transaction_id=COALESCE(?,transaction_id),updated=? WHERE item_id=?",
            (
                state,
                message,
                checkout_id,
                total,
                action_url,
                buyer_id,
                transaction_id,
                time.time(),
                item_id,
            ),
        )
        if watch is not None:
            from vinted_payment_watch import register
            register(conn, item_id, *watch)
        elif state in ("needs_action", "paid", "payment_failed"):
            conn.execute("UPDATE vinted_payment_watch SET next_check=? WHERE item_id=?", (time.time(), item_id))
    if watch is not None or state in ("needs_action", "paid", "payment_failed"):
        from vinted_payment_watch import wake
        wake()


def result(item_id):
    with closing(connection()) as conn:
        row = conn.execute(
            "SELECT * FROM vinted_buy_attempts WHERE item_id=?", (item_id,)
        ).fetchone()
    return dict(row) if row else None


def history():
    with closing(connection()) as conn:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT a.*,o.title,o.url FROM vinted_buy_attempts a LEFT JOIN alert_outbox o ON o.item_id=a.item_id ORDER BY a.updated DESC LIMIT 20"
            )
        ]


def claim(row, *, recover_preparing=False):
    checkpoint()
    with closing(connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        saved = conn.execute(
            "SELECT * FROM vinted_buy_attempts WHERE item_id=?", (row["item_id"],)
        ).fetchone()
        retryable = {"failed_before_payment", "cancelled"}
        if recover_preparing:
            # Only the caller holding _purchase_slot() may recover this state:
            # no live checkout can hold the same process-wide lock. Payment is
            # never sent until the distinct durable 'paying' marker is saved.
            retryable.add("preparing")
        if saved and saved["state"] not in retryable:
            return False
        conn.execute(
            "INSERT INTO vinted_buy_attempts(item_id,state,message,updated) VALUES (?,'preparing','Preparing checkout',?) ON CONFLICT(item_id) DO UPDATE SET state='preparing',message='Preparing checkout',checkout_id=NULL,total=NULL,action_url=NULL,buyer_id=NULL,transaction_id=NULL,updated=excluded.updated",
            (row["item_id"], time.time()),
        )
    return True


def guard_new_payment(item_id):
    """An earlier uncertain submission must be resolved before another item."""
    with closing(connection()) as conn:
        uncertain = conn.execute(
            "SELECT item_id,state FROM vinted_buy_attempts WHERE item_id<>? AND state IN ('paying','unknown','needs_action') ORDER BY updated,item_id LIMIT 1",
            (str(item_id),),
        ).fetchone()
    if uncertain:
        identity = str(uncertain["item_id"])
        item = (
            "Vinted item " + identity
            if re.fullmatch(r"[0-9]{1,24}", identity)
            else "a saved Vinted item"
        )
        state = {
            "paying": "awaits confirmation",
            "unknown": "remains unconfirmed",
            "needs_action": "needs payment or bank confirmation",
        }[uncertain["state"]]
        raise buyer.BuyerError(
            f"A previous payment for {item} {state}. Check that item in Vinted "
            "Purchases before buying another item. No new payment was sent.",
            reason="earlier_payment_uncertain",
        )


def resolve_failed(item_id, expected_updated):
    """Record an owner's explicit failed-payment decision, never retry payment."""
    return resolve_owned(item_id, expected_updated, "miss")


@vinted_autobuy.reconciliation
def resolve_owned(item_id, expected_updated, decision, *, close_item_id=None,
                  from_purchase_status=False, shared_group=None):
    """Record an authorised got/miss decision without contacting Vinted."""
    # Wait briefly for an in-flight payment or status read to finish. Its
    # result always wins if it changes the attempt before the owner's tap.
    with buyer.exclusive(wait_seconds=4 if from_purchase_status else 0):
        return _resolve_owned(
            item_id, expected_updated, decision, close_item_id=close_item_id,
            from_purchase_status=from_purchase_status, shared_group=shared_group,
        )


def _resolve_failed(item_id, expected_updated):
    """Compatibility entry point for a caller already holding the buyer lock."""
    return _resolve_owned(item_id, expected_updated, "miss")


def _owner_audit_table(conn, *, processing=False):
    # The older owner ledger restricts original_state to unknown/needs_action.
    # Keep it intact and audit explicit decisions on paying attempts separately.
    table = "vinted_owner_processing_resolutions" if processing else "vinted_owner_purchase_resolutions"
    states = "'paying'" if processing else "'unknown','needs_action'"
    conn.execute(f"""CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY,
            item_id TEXT NOT NULL,
            operation TEXT NOT NULL CHECK(operation IN ('got','miss')),
            original_state TEXT NOT NULL CHECK(original_state IN ({states})),
            original_updated REAL NOT NULL,
            original_attempt TEXT NOT NULL,
            resolved_at REAL NOT NULL,
            UNIQUE(item_id,original_updated)
        )""")
    return table


def _resolve_owned(item_id, expected_updated, decision, *, close_item_id=None,
                   from_purchase_status=False, shared_group=None):
    """Recheck the exact durable attempt while holding the buyer lock."""
    if not isinstance(decision, str) or decision not in ("got", "miss"):
        raise buyer.BuyerError(
            "Choose whether you got this exact item before resetting Autobuy.",
            reason="resolution_invalid",
        )
    if not isinstance(item_id, str) or not re.fullmatch(r"[0-9]{1,24}", item_id):
        raise buyer.BuyerError(
            "Choose the exact existing Vinted attempt to resolve.",
            reason="resolution_invalid",
        )
    if close_item_id is not None and (
        not isinstance(close_item_id, str)
        or not re.fullmatch(r"[0-9]{1,24}", close_item_id)
        or close_item_id == item_id
    ):
        raise buyer.BuyerError(
            "Choose the exact different alert to close after this purchase decision.",
            reason="resolution_invalid",
        )
    if not isinstance(expected_updated, str):
        raise buyer.BuyerError(
            "Reload the saved payment attempt before confirming its result.",
            reason="resolution_stale",
        )
    try:
        version = float(expected_updated)
        if (
            not math.isfinite(version)
            or version <= 0
            or str(version) != expected_updated
        ):
            raise ValueError
    except (ValueError, OverflowError):
        raise buyer.BuyerError(
            "Reload the saved payment attempt before confirming its result.",
            reason="resolution_stale",
        ) from None
    with closing(connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if shared_group is not None:
            from telegram_shared_alerts import current

            if not from_purchase_status or current(conn) != shared_group:
                raise buyer.BuyerError(
                    "Sharing has changed. Open Purchase status from the current Finder group.",
                    reason="resolution_not_allowed",
                )

        def close_source_alert():
            if close_item_id is None:
                return
            conn.execute(
                "INSERT INTO vinted_buy_attempts(item_id,state,message,updated) "
                "VALUES (?,'closed',?,?) ON CONFLICT(item_id) DO UPDATE SET "
                "state='closed',message=excluded.message,updated=excluded.updated "
                "WHERE vinted_buy_attempts.state IN ('preparing','failed_before_payment')",
                (
                    close_item_id,
                    (
                        "This alert was closed after resolving an earlier payment. "
                        "Use Autobuy on new items."
                    ),
                    time.time(),
                ),
            )

        saved = conn.execute(
            "SELECT * FROM vinted_buy_attempts WHERE item_id=?", (item_id,)
        ).fetchone()
        if not saved:
            raise buyer.BuyerError(
                "This saved payment attempt no longer exists.",
                reason="resolution_invalid",
            )
        conn.execute("""CREATE TABLE IF NOT EXISTS vinted_payment_resolutions (
                id INTEGER PRIMARY KEY,
                item_id TEXT NOT NULL,
                operation TEXT NOT NULL CHECK(operation='owner_confirmed_failed'),
                original_state TEXT NOT NULL CHECK(original_state IN ('unknown','needs_action')),
                original_updated REAL NOT NULL,
                original_attempt TEXT NOT NULL,
                resolved_at REAL NOT NULL,
                UNIQUE(item_id,operation,original_updated)
            )""")
        # Keep the existing failed-only audit table intact. New owner purchase
        # decisions use a separate additive table, preserving older records and
        # distinguishing owner confirmation from independently verified payment.
        ledgers = [_owner_audit_table(conn)]
        if from_purchase_status:
            ledgers.append(_owner_audit_table(conn, processing=True))
        resolved_state = "paid" if decision == "got" else "payment_failed"
        previous_decision = any(
            conn.execute(
                f"SELECT 1 FROM {ledger} WHERE item_id=? AND operation=? AND original_updated=? AND resolved_at=?",
                (item_id, decision, version, saved["updated"]),
            ).fetchone()
            for ledger in ledgers
        )
        legacy_failed = (
            decision == "miss"
            and conn.execute(
                "SELECT 1 FROM vinted_payment_resolutions WHERE item_id=? "
                "AND operation='owner_confirmed_failed' AND original_updated=? AND resolved_at=?",
                (item_id, version, saved["updated"]),
            ).fetchone()
        )
        if saved["state"] == resolved_state and (previous_decision or legacy_failed):
            close_source_alert()
            return dict(saved)
        if saved["state"] not in ("unknown", "needs_action") and not (
            from_purchase_status and saved["state"] == "paying"
        ):
            raise buyer.BuyerError(
                "Only an unconfirmed existing payment can be resolved this way. "
                "No saved payment state was changed.",
                reason="resolution_not_allowed",
            )
        if str(float(saved["updated"])) != expected_updated:
            raise buyer.BuyerError(
                "This payment attempt changed. Reload it and check Vinted "
                "Purchases before confirming its result.",
                reason="resolution_stale",
            )
        snapshot = {
            key: saved[key]
            for key in (
                "item_id",
                "state",
                "message",
                "checkout_id",
                "total",
                "buyer_id",
                "transaction_id",
                "updated",
            )
        }
        actor = "Owner" if shared_group is None else "Shared buyer"
        if shared_group is not None:
            snapshot["confirmed_by"] = "shared_buyer"
        resolved_at = time.time()
        original_attempt = json.dumps(snapshot, sort_keys=True, allow_nan=False)
        ledger = ledgers[-1] if saved["state"] == "paying" else ledgers[0]
        conn.execute(
            f"INSERT INTO {ledger} "
            "(item_id,operation,original_state,original_updated,original_attempt,resolved_at) "
            "VALUES (?,?,?,?,?,?)",
            (
                item_id,
                decision,
                saved["state"],
                saved["updated"],
                original_attempt,
                resolved_at,
            ),
        )
        # Preserve failed-payment compatibility records for the two states
        # their historical schema accepts. The owner ledger records all three.
        if decision == "miss" and saved["state"] in ("unknown", "needs_action"):
            conn.execute(
                "INSERT INTO vinted_payment_resolutions "
                "(item_id,operation,original_state,original_updated,original_attempt,resolved_at) "
                "VALUES (?,'owner_confirmed_failed',?,?,?,?)",
                (
                    item_id,
                    saved["state"],
                    saved["updated"],
                    original_attempt,
                    resolved_at,
                ),
            )
        changed = conn.execute(
            "UPDATE vinted_buy_attempts SET state=?,message=?,updated=? "
            "WHERE item_id=? AND state=? AND updated=?",
            (
                resolved_state,
                (
                    f"{actor} confirmed they purchased this item; no payment resubmitted."
                    if decision == "got"
                    else f"{actor} confirmed this attempt failed; no payment resubmitted."
                ),
                resolved_at,
                item_id,
                saved["state"],
                saved["updated"],
            ),
        )
        if changed.rowcount != 1:
            raise buyer.BuyerError(
                "This payment attempt changed. No saved payment state was changed.",
                reason="resolution_stale",
            )
        # An owner attestation is final for this attempt. The watcher must
        # never announce it as an independently verified marketplace result.
        conn.execute(
            "DELETE FROM vinted_payment_watch WHERE item_id=? AND checkout_id=?",
            (item_id, saved["checkout_id"]),
        )
        close_source_alert()
        outcome = dict(
            conn.execute(
                "SELECT * FROM vinted_buy_attempts WHERE item_id=?", (item_id,)
            ).fetchone()
        )
    logger.info("Autobuy %s resolution item=%s decision=%s", actor.lower(), item_id, decision)
    return outcome


def log_setup_block(row, exc, *, source):
    """Record fixed blocker labels, never exception text or private values."""
    reason = (
        exc.reason
        if isinstance(exc.reason, str)
        and exc.reason
        in {
            "not_connected",
            "disabled",
            "search_inactive",
            "budget_invalid",
            "url_limit_invalid",
            "earlier_payment_uncertain",
            "item_approval_required",
            "busy",
        }
        else "not_confirmed"
    )
    identity = str(row.get("item_id", ""))
    item = identity if re.fullmatch(r"[0-9]{1,24}", identity) else "invalid"
    status = (
        exc.status if type(exc.status) is int and 100 <= exc.status <= 599 else None
    )
    logger.info(
        "Autobuy blocked source=%s item=%s reason=%s http=%s",
        source if source in ("callback", "reply") else "unknown",
        item,
        reason,
        status,
    )


def checkout_item_details(components, summary, *, item_id=None):
    """Read the current frontend's single order item, never an aggregate subtotal."""
    button = components.get("pay_button_v2")
    embedded = button.get("order_summary_v2") if isinstance(button, dict) else None
    found = []
    seen = set()
    for source in (
        summary,
        components.get("item_presentation_escrow_v2"),
        embedded,
    ):
        if source is None or id(source) in seen:
            continue
        seen.add(id(source))
        if not isinstance(source, dict):
            raise buyer.BuyerError("Vinted did not return readable checkout items.")
        items = source.get("order_items")
        if items is None:
            continue
        if (
            not isinstance(items, list)
            or len(items) != 1
            or not isinstance(items[0], dict)
        ):
            raise buyer.BuyerError(
                "Vinted did not confirm a single item for this checkout."
            )
        item = items[0]
        identity = str(item.get("id", ""))
        if not re.fullmatch(r"[0-9]{1,24}", identity) or (
            item_id is not None and identity != str(item_id)
        ):
            raise buyer.BuyerError(
                "Vinted did not confirm the selected item in this checkout."
            )
        price = cents(item.get("price"))
        pricing = item.get("pricing")
        if pricing is not None:
            if not isinstance(pricing, dict):
                raise buyer.BuyerError("Vinted did not return readable item pricing.")
            # The current item-presentation plugins render pricing.final_price.
            price = cents(pricing.get("final_price"))
        title = item.get("title")
        found.append(
            {
                "id": identity,
                "price": price,
                "title": (
                    "".join(char for char in title[:200] if ord(char) >= 32)
                    if isinstance(title, str)
                    else ""
                ),
            }
        )
    if found:
        if any(
            (item["id"], item["price"]) != (found[0]["id"], found[0]["price"])
            for item in found[1:]
        ):
            raise buyer.BuyerError(
                "Vinted's checkout item prices or identities disagree."
            )
        return found[0]
    if "pay_button_v2" in components:
        raise buyer.BuyerError(
            "Vinted did not confirm a single item price in this checkout."
        )
    # Older checkout DTOs expose the item subtotal directly and no current button.
    subtotal = summary.get("subtotal")
    return {
        "id": None,
        "title": "",
        "price": cents(subtotal.get("price") if isinstance(subtotal, dict) else None),
    }


def checkout_amounts(checkout):
    """Keep the full purchase cost separate from the remaining payment due."""
    if not isinstance(checkout, dict):
        raise buyer.BuyerError("Vinted did not return a valid checkout.")
    components = checkout.get("components") or {}
    if not isinstance(components, dict):
        raise buyer.BuyerError("Vinted did not return readable checkout details.")
    # Only an explicit checkout total is accepted. A subtotal or listing price
    # can omit delivery and buyer protection, so neither is a payment fallback.
    pay_button = components.get("pay_button_v2")
    if "pay_button_v2" in components and not isinstance(pay_button, dict):
        raise buyer.BuyerError("Vinted did not return a readable checkout total.")
    current = pay_button is not None
    summary = components.get("order_summary_v2")
    if summary is None:
        summary = components.get("order_summary")
    if summary is None and current:
        summary = pay_button.get("order_summary_v2")
    if not isinstance(summary, dict):
        raise buyer.BuyerError("Vinted did not return a readable checkout total.")
    # The native pay button renders the amount still payable. A documented
    # wallet deduction can fund part of the purchase without lowering its cost.
    total_part = (pay_button if pay_button is not None else summary).get("total") or {}
    payment_due = cents(
        total_part.get("price") if isinstance(total_part, dict) else None
    )
    if pay_button is not None and summary.get("total") is not None:
        old_total = summary["total"]
        if (
            not isinstance(old_total, dict)
            or cents(old_total.get("price")) != payment_due
        ):
            raise buyer.BuyerError(
                "Vinted's checkout totals disagree. No payment was sent."
            )
    summaries = [summary]
    embedded = pay_button.get("order_summary_v2") if current else None
    if embedded is not None and embedded is not summary:
        if not isinstance(embedded, dict):
            raise buyer.BuyerError("Vinted did not confirm the checkout funding.")
        summaries.append(embedded)
    credits = []
    for source in summaries:
        deductions = source.get("deductions", [])
        if not isinstance(deductions, list) or len(deductions) > 20:
            raise buyer.BuyerError("Vinted did not confirm the checkout funding.")
        credit = 0
        wallet_seen = False
        for deduction in deductions:
            if (
                not isinstance(deduction, dict)
                or deduction.get("type") != "order-summary-wallet-deduction"
                or wallet_seen
            ):
                raise buyer.BuyerError("Vinted did not confirm the checkout funding.")
            price = deduction.get("price")
            if not isinstance(price, dict):
                raise buyer.BuyerError("Vinted did not confirm the checkout funding.")
            try:
                amount = Decimal(str(price.get("amount", price.get("value"))))
                if not amount.is_finite() or amount > 0:
                    raise ValueError
            except (InvalidOperation, ValueError, TypeError):
                raise buyer.BuyerError(
                    "Vinted did not confirm a valid balance credit."
                ) from None
            credit = cents(dict(price, amount=str(-amount)))
            wallet_seen = True
        credits.append(credit)
    if len(set(credits)) != 1:
        raise buyer.BuyerError("Vinted's checkout balance credits disagree.")
    wallet_credit = credits[0]
    total = payment_due + wallet_credit
    if total > 100000000:
        raise buyer.BuyerError("Vinted did not confirm the checkout funding.")
    if wallet_credit:
        # Never promote an arbitrary subtotal to an all-in total. Accept it
        # only as an independent check of payable + the explicit wallet credit.
        for source in summaries:
            subtotal = source.get("subtotal")
            if not isinstance(subtotal, dict) or cents(subtotal.get("price")) != total:
                raise buyer.BuyerError("Vinted's checkout funding amounts disagree.")
    return {
        "total": total,
        "payment_due": payment_due,
        "wallet_credit": wallet_credit,
    }


def checkout_prices(checkout, item_price, maximum, *, item_id=None, alert_price_limit=None):
    amounts = checkout_amounts(checkout)
    total = amounts["total"]
    components = checkout["components"]
    pay_button = components.get("pay_button_v2")
    current = pay_button is not None
    summary = components.get("order_summary_v2")
    if summary is None:
        summary = components.get("order_summary")
    if summary is None and current:
        summary = pay_button.get("order_summary_v2")
    current_item = checkout_item_details(components, summary, item_id=item_id)
    minimum_total = item_price if alert_price_limit is None else current_item["price"]
    if total < minimum_total:
        raise buyer.BuyerError(
            "Autobuy stopped: Vinted's checkout total could not be verified."
        )
    item_maximum = item_price if alert_price_limit is None else alert_price_limit
    if current_item["price"] > item_maximum:
        raise buyer.BuyerError(
            f"The item price changed during checkout to £{current_item['price']/100:.2f}. No payment was sent.",
            reason="price_increased",
        )
    if maximum is not None and total > maximum:
        raise buyer.BuyerError(
            f"Over budget: £{total/100:.2f} including fees and delivery; this search's maximum total is £{maximum/100:.2f}. No payment was sent.",
            reason="total_over_budget",
        )
    checksum = checkout.get("checksum")
    if (
        checkout.get("errors")
        or summary.get("errors")
        or not isinstance(checksum, str)
        or not checksum
        or len(checksum) > 8192
        or any(ord(char) < 32 or ord(char) == 127 for char in checksum)
        or any(
            isinstance(component, dict) and component.get("errors")
            for component in components.values()
        )
    ):
        raise buyer.BuyerError(
            "Vinted needs checkout details before this item can be paid for."
        )
    for key in ("shipping_address", "payment_method"):
        if not isinstance(components.get(key), dict) or not components[key]:
            raise buyer.BuyerError(
                "Set your delivery address and payment method in Vinted first."
            )
    payment = components["payment_method"]
    if current or any(
        key in payment for key in ("selected_payment_method", "cards", "pay_in_methods")
    ):
        selected = payment.get("selected_payment_method")
        method = selected.get("pay_in_method") if isinstance(selected, dict) else None
        code = method.get("payment_method") if isinstance(method, dict) else None
        if not isinstance(code, str) or not code:
            raise buyer.BuyerError(
                "Choose and save your payment method in Vinted first."
            )
        if code.lower() in ("card", "credit_card"):
            card = selected.get("credit_card")
            if not isinstance(card, dict) or card.get("expired") is not False:
                raise buyer.BuyerError(
                    "Choose a valid saved payment card in Vinted first."
                )
    elif not payment.get("id"):
        raise buyer.BuyerError("Choose and save your payment method in Vinted first.")
    address = components["shipping_address"]
    if (
        current
        or any(
            key in address
            for key in ("address", "address_is_missing", "shipping_order_id")
        )
    ) and (
        not isinstance(address.get("address"), dict)
        or not address["address"].get("id")
        or address["address"].get("is_complete") is not True
        or address.get("address_is_missing")
    ):
        raise buyer.BuyerError(
            "Complete and save your delivery address in Vinted first."
        )
    shipping = components.get("shipping_pickup_details") or {}
    options = components.get("shipping_pickup_options") or {}
    # Choices must be confirmed by Vinted, whether saved or selected below.
    if (
        not isinstance(shipping, dict)
        or not isinstance(options, dict)
        or not shipping
        or shipping.get("errors")
        or options.get("errors")
        or options.get("address_is_missing")
        or options.get("selected_pickup_option") is None
        or type(options.get("selected_pickup_option")) not in (int, str)
        or (
            not options.get("selected_pickup_option")
            and "pickup_details" not in shipping
        )
    ):
        raise buyer.BuyerError("Choose and save your delivery option in Vinted first.")
    if current or "pickup_details" in shipping:
        details = shipping.get("pickup_details")
        choices = options.get("pickup_options")
        if not isinstance(details, dict) or not isinstance(choices, dict):
            raise buyer.BuyerError(
                "Choose and save your delivery option in Vinted first."
            )
        selected_types = [
            kind
            for kind in ("home", "pickup")
            if isinstance(choices.get(kind), dict)
            and choices[kind].get("pickup_option_type")
            == options["selected_pickup_option"]
        ]
        rate = details.get("selected_rate_uuid")
        if len(selected_types) != 1 or not isinstance(rate, str) or not rate:
            raise buyer.BuyerError(
                "Choose and save your delivery option in Vinted first."
            )
        if selected_types[0] == "pickup":
            point = details.get("shipping_point")
            if (
                not isinstance(point, dict)
                or not (point.get("uuid") or point.get("code"))
                or (point.get("rate_uuid") is not None and point["rate_uuid"] != rate)
            ):
                raise buyer.BuyerError(
                    "Choose and save your pickup point in Vinted first."
                )
        else:
            receiver = shipping.get("receiver_address")
            selected_address = address.get("address", address)
            if (
                not isinstance(receiver, dict)
                or receiver.get("id") != selected_address.get("id")
                or receiver.get("is_complete") is not True
            ):
                raise buyer.BuyerError(
                    "Save your home delivery address in Vinted first."
                )
    contact = components.get("shipping_contact")
    if contact is not None:
        if not isinstance(contact, dict) or contact.get("errors"):
            raise buyer.BuyerError("Check your saved delivery contact in Vinted first.")
        if contact.get("is_receiver_phone_number_required") is True and (
            not isinstance(contact.get("phone_number"), str)
            or not contact["phone_number"].strip()
        ):
            raise buyer.BuyerError("Save your delivery phone number in Vinted first.")
    return total


def choice_preferences(config):
    preferences = {
        "pickup_mode": config["pickup_mode"],
        "preferred_card_last4": config["preferred_card_last4"],
    }
    target = pickup_policy.required_point()
    if target is not None:
        preferences["required_inpost_point"] = target
    return preferences


def coordinates(value):
    if not isinstance(value, dict):
        raise TypeError
    result = []
    for key, bound in (("latitude", 90), ("longitude", 180)):
        raw = value.get(key)
        if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
            raise TypeError
        number = float(raw)
        if not math.isfinite(number) or not -bound <= number <= bound:
            raise ValueError
        result.append(number)
    return tuple(result)


def choice_id(value):
    return (
        isinstance(value, str)
        and 0 < len(value) <= 200
        and all(32 <= ord(char) < 127 for char in value)
    )


def _pickup_inputs(components):
    address_component = components.get("shipping_address") or {}
    address = address_component.get("address") or {}
    shipping = components.get("shipping_pickup_details") or {}
    option = (components.get("shipping_pickup_options") or {}).get("pickup_options")
    pickup = option.get("pickup") if isinstance(option, dict) else None
    order_id = str(shipping.get("shipping_order_id", ""))
    if (
        not address.get("id")
        or address.get("is_complete") is not True
        or address_component.get("address_is_missing")
        or address.get("country_code") != "GB"
        or not re.fullmatch(r"[0-9]{1,24}", order_id)
        or (
            address_component.get("shipping_order_id") is not None
            and str(address_component["shipping_order_id"]) != order_id
        )
        or not isinstance(pickup, dict)
        or type(pickup.get("pickup_option_type")) not in (int, str)
    ):
        raise buyer.BuyerError(
            "Vinted did not confirm pickup delivery for your saved UK address."
        )
    try:
        latitude, longitude = coordinates(address.get("coordinates"))
    except (ValueError, TypeError, OverflowError):
        raise buyer.BuyerError(
            "Vinted did not provide coordinates for your saved address. Save a complete address in Vinted first."
        ) from None
    return address, pickup, order_id, latitude, longitude


def nearest_pickup(client, components, *, required=None, shipping_maximum=None):
    address, pickup, order_id, latitude, longitude = _pickup_inputs(components)
    data = client.request(
        "GET",
        f"/shipping-estimation/external/shipping_orders/{order_id}/nearby_pickup_points",
        params={"country_code": "GB", "latitude": latitude, "longitude": longitude},
    )
    points = data.get("shipping_points") if isinstance(data, dict) else None
    rates = data.get("shipping_rates") if isinstance(data, dict) else None
    if (
        not isinstance(points, list)
        or not isinstance(rates, list)
        or len(points) > 1000
        or len(rates) > 100
    ):
        raise buyer.BuyerError(
            "Vinted did not return readable pickup points and rates.", reason="pickup_options_unreadable"
        )
    eligible = {}
    known_rates = set()
    for rate in rates:
        if not isinstance(rate, dict) or not choice_id(rate.get("rate_uuid")):
            continue
        rate_id = rate["rate_uuid"]
        if rate_id in known_rates:
            raise buyer.BuyerError("Vinted returned conflicting pickup rates.", reason="pickup_rate_ambiguous")
        known_rates.add(rate_id)
        if pickup_policy.unavailable(rate) or rate.get("verification_service_type"):
            continue
        try:
            price = cents(rate.get("price"))
        except buyer.BuyerError:
            continue
        eligible[rate_id] = (price, rate)
    candidates = []
    unreadable = 0
    bound = 0
    lat = math.radians(latitude)
    for entry in points:
        point = entry.get("point") if isinstance(entry, dict) else None
        if (
            not isinstance(point, dict)
            or not choice_id(point.get("uuid"))
            or not choice_id(point.get("code"))
        ):
            unreadable += 1
            continue
        # Vinted can bind a rate to the shipping-point entry or to its nested
        # point. Never infer a rate from the courier name or nearby points.
        rate_id = point.get("rate_uuid")
        entry_rate = entry.get("rate_uuid")
        if rate_id is None:
            rate_id = entry_rate
        if not choice_id(rate_id) or (entry_rate is not None and entry_rate != rate_id):
            unreadable += 1
            continue
        if rate_id not in eligible:
            unreadable += int(rate_id not in known_rates)
            continue
        price, rate = eligible[rate_id]
        if pickup_policy.unavailable(entry, point) or pickup_policy.carrier(point, entry, rate) is None:
            continue
        point = dict(point, rate_uuid=rate_id)
        bound += 1
        if required is not None:
            choice = pickup_policy.choice(point, rate, required, entry=entry)
            if choice is None:
                continue
            distance, operator = choice  # Rank the exact shop's available pickup services.
            point = dict(point, finder_selected_carrier=operator, finder_fallback=distance == 2)
        else:
            try:
                point_lat, point_lon = coordinates(point)
            except (ValueError, TypeError, OverflowError):
                continue
            delta_lat = math.radians(point_lat - latitude)
            delta_lon = math.radians(point_lon - longitude)
            square = (
                math.sin(delta_lat / 2) ** 2
                + math.cos(lat)
                * math.cos(math.radians(point_lat))
                * math.sin(delta_lon / 2) ** 2
            )
            distance = 6371000 * 2 * math.asin(math.sqrt(min(1, max(0, square))))
        candidates.append(
            (
                distance,
                price,
                point["code"],
                point["uuid"],
                point["rate_uuid"],
                point,
            )
        )
    if required is not None:
        # One shop can have a different point code for each pickup network.
        # Multiple locations for the same operator at the same preference are ambiguous.
        locations = {}
        for rank, _, code, point_id, _, point in candidates:
            group = (rank, point["finder_selected_carrier"])
            locations.setdefault(group, set()).add((code, point_id))
        matches = len(candidates)
        candidates = [candidate for candidate in candidates
                      if len(locations[(candidate[0], candidate[-1]["finder_selected_carrier"])]) == 1]
        logger.info(
            "Autobuy pickup lookup: points=%d rates=%d eligible_rates=%d bound_points=%d "
            "unreadable_points=%d shop_matches=%d unambiguous_choices=%d",
            len(points), len(rates), len(eligible), bound, unreadable, matches, len(candidates),
        )
        if not candidates:
            shop = required.get("name") or "your selected shop"
            if matches:
                raise buyer.BuyerError(
                    f"Vinted returned multiple collection points for the same courier at {shop}. "
                    "Finder could not verify which one to use.", reason="pickup_point_ambiguous",
                )
            if unreadable:
                raise buyer.BuyerError(
                    f"Finder could not confirm a courier at {shop}. Some pickup points had "
                    "missing or inconsistent identifiers or rates.", reason="pickup_options_unreadable",
                )
            raise buyer.BuyerError(
                f"Finder could not match an available pickup rate to {shop} in Vinted’s options for this item.",
                reason="pickup_shop_unmatched",
            )
    if not candidates:
        raise buyer.BuyerError(
            "Vinted did not return an available pickup point for your saved address."
        )
    if shipping_maximum is not None:
        affordable = [candidate for candidate in candidates if candidate[1] <= shipping_maximum]
        if affordable:
            candidates = affordable
    _, price, _, _, _, point = min(candidates, key=lambda candidate: candidate[:5])
    if shipping_maximum is not None:
        point = dict(point, finder_rate_price=price)
    return address["id"], pickup["pickup_option_type"], point


def preferred_payment(payment, last4):
    selected = payment.get("selected_payment_method") or {}
    method = selected.get("pay_in_method") or {}
    code = method.get("payment_method")
    card = selected.get("credit_card") or {}
    methods = payment.get("pay_in_methods")
    if (
        code == "balance"
        and isinstance(methods, list)
        and any(
            isinstance(method, dict)
            and method.get("payment_method") == "balance"
            and method.get("enabled") is not True
            for method in methods
        )
    ):
        raise buyer.BuyerError(
            "Vinted did not confirm an available balance for this checkout."
        )
    if code == "balance" or (
        code in ("card", "credit_card")
        and card.get("last4") == last4
        and card.get("expired") is False
    ):
        return None
    cards = payment.get("cards")
    if not isinstance(methods, list) or not isinstance(cards, list):
        raise buyer.BuyerError(
            "Vinted did not confirm your preferred saved card or an available balance."
        )
    valid = [
        card
        for card in cards
        if isinstance(card, dict)
        and card.get("last4") == last4
        and card.get("expired") is False
        and re.fullmatch(r"[0-9]{1,24}", str(card.get("id", "")))
    ]
    card_methods = [
        method["payment_method"]
        for method in methods
        if isinstance(method, dict)
        and method.get("enabled") is True
        and method.get("payment_method") in ("card", "credit_card")
    ]
    if len(valid) == 1 and card_methods:
        return {"card_id": str(valid[0]["id"]), "payment_method": card_methods[0]}
    if any(
        isinstance(method, dict)
        and method.get("enabled") is True
        and method.get("payment_method") == "balance"
        for method in methods
    ):
        return {"payment_method": "balance"}
    raise buyer.BuyerError(
        "Your preferred saved card or an available Vinted balance could not be confirmed."
    )


def check_shipping_charge(components, maximum, *, selected_rate_price=None):
    """Use the final shipping line or the GBP rate confirmed for this exact pickup."""
    button = components.get("pay_button_v2") or {}
    amounts = []
    summaries = (
        components.get("order_summary"),
        components.get("order_summary_v2"),
        button.get("order_summary_v2") if isinstance(button, dict) else None,
    )
    for summary in summaries:
        if not isinstance(summary, dict):
            continue
        for key in ("shipping", "shipping_price", "shipping_fee", "delivery_price"):
            if summary.get(key) is not None:
                charge = summary[key]
                if isinstance(charge, dict):
                    charge = charge.get("price", charge)
                amounts.append(vinted_budget.money(charge))
        fees = summary.get("fees")
        if isinstance(fees, list):
            shipping_types = ("shipping", "delivery", "order-summary-shipping", "order-summary-shipping-fee")
            shipping = [fee for fee in fees if isinstance(fee, dict) and fee.get("type") in shipping_types]
            if shipping:
                amounts.append(vinted_budget.money(shipping[0].get("price")) if len(shipping) == 1 else None)
    price = selected_rate_price
    if amounts:
        price = amounts[0] if len(set(amounts)) == 1 else None
    if price is None:
        raise buyer.BuyerError(
            "Vinted did not confirm the shipping price in GBP. No payment was sent.",
            reason="shipping_unverified",
        )
    if price > maximum:
        raise buyer.BuyerError(
            f"Shipping is £{price/100:.2f}. Your maximum is £{maximum/100:.2f}. No payment was sent.",
            reason="shipping_over_limit",
        )


def _checkout_components():
    return {
        "additional_service": {},
        "payment_method": {},
        "shipping_address": {},
        "shipping_pickup_options": {},
        "shipping_pickup_details": {},
    }


def _pickup_refresh_mode(checkout, item_id, price, preferences):
    """Decide only whether this build can supply a fresh pickup lookup.

    No build is used for payment. The selected point, rate and all payment
    data must still come back on a new checkout response for this purchase.
    """
    if not preferences.get("required_inpost_point") or not vinted_autobuy.in_purchase():
        return "standard"
    components = checkout.get("components")
    if not isinstance(components, dict) or not checkout.get("checksum"):
        return "incomplete"
    if checkout.get("errors") or any(
        isinstance(c, dict) and c.get("errors") for c in components.values()
    ):
        return "incomplete"
    button = components.get("pay_button_v2")
    if not isinstance(button, dict):
        return "item"
    summary = components.get("order_summary_v2") or button.get("order_summary_v2")
    if not isinstance(summary, dict):
        return "item"
    missing = "item"
    try:
        item = checkout_item_details(components, summary, item_id=item_id)
        if item["id"] != str(item_id) or item["price"] != price:
            return "item"
        missing = "delivery"
        address, _, order, _, _ = _pickup_inputs(components)
        if not all(
            re.fullmatch(r"[1-9][0-9]{0,23}", str(i)) for i in (address["id"], order)
        ):
            return "delivery"
        missing = "payment"
        last4 = preferences["preferred_card_last4"]
        if last4:
            preferred_payment(components["payment_method"], last4)
    except (
        buyer.BuyerError,
        KeyError,
        AttributeError,
        TypeError,
        ValueError,
        OverflowError,
    ):
        # No network request has been made here. Get the full set of fields
        # using the usual load when the build is partial or ambiguous.
        return missing
    return "combined"


def configure_checkout_choices(
    client, checkout, config, *, shipping_maximum=None, refresh_with_pickup=False
):
    """Select only the owner's preferences through the current first-party API."""
    checkpoint()
    preferences = choice_preferences(config)
    if refresh_with_pickup and not preferences.get("required_inpost_point"):
        raise buyer.BuyerError("Your collection settings changed. No payment was sent.")
    if preferences == {"pickup_mode": "saved", "preferred_card_last4": ""}:
        if shipping_maximum is not None:
            check_shipping_charge(checkout.get("components") or {}, shipping_maximum)
        return checkout
    purchase_id = str(checkout.get("id", ""))
    components = checkout.get("components")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", purchase_id) or not isinstance(
        components, dict
    ):
        raise buyer.BuyerError("Vinted did not confirm readable checkout choices.")
    changes = {}
    expected = None
    selected_rate_price = None
    required = preferences.get("required_inpost_point")
    if required is not None or config["pickup_mode"] == "nearest":
        address_id, pickup_type, point = nearest_pickup(
            client, components, required=required, shipping_maximum=shipping_maximum
        )
        quoted_order = str(components["shipping_pickup_details"].get("shipping_order_id"))
        expected = address_id, pickup_type, point
        details = (
            {}
            if refresh_with_pickup
            else (components.get("shipping_pickup_details") or {}).get("pickup_details")
            or {}
        )
        current_point = details.get("shipping_point") or {}
        if refresh_with_pickup or (
            details.get("selected_rate_uuid"),
            current_point.get("uuid"),
            current_point.get("code"),
            (components.get("shipping_pickup_options") or {}).get(
                "selected_pickup_option"
            ),
        ) != (point["rate_uuid"], point["uuid"], point["code"], pickup_type):
            changes["shipping_pickup_options"] = {"pickup_type": pickup_type}
            changes["shipping_pickup_details"] = {
                "rate_uuid": point["rate_uuid"],
                "point_code": point["code"],
                "point_uuid": point["uuid"],
            }
    last4 = config["preferred_card_last4"]
    if last4:
        payment = components.get("payment_method")
        if not isinstance(payment, dict):
            raise buyer.BuyerError("Vinted did not return readable payment choices.")
        change = preferred_payment(payment, last4)
        if change:
            changes["payment_method"] = change
    if refresh_with_pickup:
        # Request the same fresh components as the normal load, together
        # with the exact selection. Never pay using the initial checksum.
        changes = {**_checkout_components(), **changes}
    if changes:
        checkpoint()
        updated = client.request(
            "PUT", f"/api/v2/purchases/{purchase_id}/checkout", {"components": changes}
        )
        checkout = updated.get("checkout")
        if (
            not isinstance(checkout, dict)
            or str(checkout.get("id")) != purchase_id
            or not isinstance(checkout.get("components"), dict)
        ):
            raise buyer.BuyerError(
                "Vinted did not confirm your selected checkout choices."
            )
        components = checkout["components"]
    if expected:
        address_id, pickup_type, point = expected
        address = (components.get("shipping_address") or {}).get("address") or {}
        if refresh_with_pickup and (
            not isinstance(components.get("pay_button_v2"), dict)
            or address.get("country_code") != "GB"
        ):
            raise buyer.BuyerError(
                "Vinted did not confirm a current UK checkout. No payment was sent."
            )
        details = (components.get("shipping_pickup_details") or {}).get(
            "pickup_details"
        ) or {}
        current_point = details.get("shipping_point") or {}
        # The selected rate on pickup_details is mandatory. Its duplicate on
        # the point is optional; a conflicting value must still block payment.
        repeated_rate = current_point.get("rate_uuid")
        rate_conflict = repeated_rate is not None and repeated_rate != point["rate_uuid"]
        if address.get("id") != address_id or rate_conflict or (
            details.get("selected_rate_uuid"),
            current_point.get("uuid"),
            current_point.get("code"),
            (components.get("shipping_pickup_options") or {}).get(
                "selected_pickup_option"
            ),
        ) != (
            point["rate_uuid"],
            point["uuid"],
            point["code"],
            pickup_type,
        ):
            if required is not None:
                shop = required.get("name") or "your selected shop"
                raise buyer.BuyerError(
                    f"Vinted did not confirm the selected point and rate for {shop} on the final checkout.",
                    reason="pickup_selection_changed",
                )
            raise buyer.BuyerError(
                "Vinted did not confirm the nearest available pickup point. No payment was sent."
            )
        if required is not None:
            shipping = components.get("shipping_pickup_details") or {}
            confirmed_point = dict(current_point, rate_uuid=details["selected_rate_uuid"])
            if pickup_policy.conflicts_with_target(
                required, confirmed_point, details, shipping,
                selected_carrier=point["finder_selected_carrier"], fallback=point["finder_fallback"],
                selected_point=point,
            ):
                shop = required.get("name") or "your selected shop"
                raise buyer.BuyerError(
                    f"Vinted returned conflicting collection details for {shop} on the final checkout.",
                    reason="pickup_location_changed",
                )
        shipping_order = str(components["shipping_pickup_details"].get("shipping_order_id"))
        address_order = components["shipping_address"].get("shipping_order_id")
        if shipping_order != quoted_order or (address_order is not None and str(address_order) != quoted_order):
            raise buyer.BuyerError("Vinted changed the shipping order before confirming the rate. No payment was sent.",
                                   reason="shipping_unverified")
        if shipping_maximum is not None:
            selected_rate_price = point["finder_rate_price"]
    if (
        last4
        and preferred_payment(components.get("payment_method") or {}, last4) is not None
    ):
        raise buyer.BuyerError(
            "Vinted did not confirm your preferred card or balance. No payment was sent."
        )
    if shipping_maximum is not None:
        check_shipping_charge(components, shipping_maximum, selected_rate_price=selected_rate_price)
    if expected and required is not None:
        logger.info("Autobuy pickup confirmed: alternate_courier=%s", point["finder_fallback"])
    return checkout


def checkout_choice_details(checkout):
    components = checkout["components"]
    selected = components["payment_method"].get("selected_payment_method") or {}
    code = (selected.get("pay_in_method") or {}).get("payment_method")
    card = selected.get("credit_card") or {}
    shipping = (components.get("shipping_pickup_details") or {}).get(
        "pickup_details"
    ) or {}
    point = shipping.get("shipping_point") or {}
    name = point.get("name")
    return {
        "signature": {
            "address_id": (components["shipping_address"].get("address") or {}).get(
                "id"
            ),
            "payment": code,
            "card_last4": (
                card.get("last4") if code in ("card", "credit_card") else None
            ),
            "point_uuid": point.get("uuid"),
            "point_code": point.get("code"),
            "rate_uuid": shipping.get("selected_rate_uuid"),
            "pickup_type": (components.get("shipping_pickup_options") or {}).get(
                "selected_pickup_option"
            ),
        },
        "pickup_name": (
            "".join(char for char in name[:150] if ord(char) >= 32)
            if isinstance(name, str)
            else ""
        ),
        "payment_label": (
            "Vinted balance"
            if code == "balance"
            else (
                f"Saved card ending {card.get('last4')}"
                if code in ("card", "credit_card")
                and re.fullmatch(r"[0-9]{4}", str(card.get("last4", "")))
                else "Saved Vinted payment method"
            )
        ),
    }


def payment_action_url(paid):
    """Read Vinted's bank-action link; never follow it or log its parameters."""
    action = paid.get("action") if isinstance(paid, dict) else None
    parameters = action.get("parameters") if isinstance(action, dict) else None
    value = parameters.get("url") if isinstance(parameters, dict) else None
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 4096
        or any(ord(char) <= 32 or ord(char) == 127 for char in value)
    ):
        return None
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
        ):
            return None
    except ValueError:
        return None
    return value


@vinted_autobuy.scoped
def ready(row):
    config = buyer.settings()
    if not config["connected"]:
        raise buyer.BuyerError(
            "Connect your Vinted buyer in Connections first.", reason="not_connected"
        )
    if not config["enabled"]:
        raise buyer.BuyerError(
            "Autobuy is off. Enable Autobuy in Connections. No purchase was started.",
            reason="disabled",
        )
    return config, vinted_budget.purchase_limits(row)


def check_item_limits(price, limits, query_id):
    if limits.item_maximum is not None and price > limits.item_maximum:
        raise buyer.BuyerError(
            f"The item is £{price/100:.2f}; search #{query_id}'s URL maximum item price is £{limits.item_maximum/100:.2f}. No payment was sent.",
            reason="item_over_url_limit",
        )
    if limits.total_maximum is not None and price > limits.total_maximum:
        raise buyer.BuyerError(
            f"Over budget: the item alone is £{price/100:.2f}; search #{query_id} has a £{limits.total_maximum/100:.2f} limit including fees and delivery. No payment was sent.",
            reason="item_over_budget",
        )


def verified_listing(client, row, config, limits):
    """Read the current item and apply the same listing gates for every caller."""
    item_id = str(row["item_id"])
    # The former item-detail API returns 404 on the current UK site. Read the
    # canonical first-party page directly with this verified account, retaining
    # its strict item parser and transport gates. A refusal never changes route.
    data = client.listing_page(row["url"], item_id)
    item = data.get("item") or {}
    if not isinstance(item, dict) or str(item.get("id")) != item_id:
        raise buyer.BuyerError(
            "Vinted did not return this listing. Its availability could not be verified. No payment was sent.",
            reason="item_unavailable",
        )
    for flag, label, code in (
        ("is_sold", "already sold", "item_sold"),
        ("is_reserved", "reserved", "item_reserved"),
        ("is_closed", "closed or removed", "item_closed"),
        ("is_hidden", "hidden or removed", "item_closed"),
    ):
        if item.get(flag):
            raise buyer.BuyerError(
                f"This item is {label} on Vinted. No payment was sent.", reason=code
            )
    if "can_buy" in item and item["can_buy"] is not True:
        raise buyer.BuyerError(
            "Vinted does not currently allow this account to buy this item. No payment was sent.",
            reason="item_unavailable",
        )
    price = item.get("price")
    if not isinstance(price, dict):
        price = {"amount": price, "currency_code": item.get("currency")}
    current_price = cents(price)
    alert_price = alert_item_price(row)
    if current_price > alert_price:
        raise buyer.BuyerError(
            f"Item price increased from £{alert_price/100:.2f} to £{current_price/100:.2f} after your alert. No payment was sent.",
            reason="price_increased",
        )
    check_item_limits(current_price, limits, row["query_id"])
    user = item.get("user")
    seller = str(
        (user.get("id") if isinstance(user, dict) else None)
        or item.get("user_id")
        or ""
    )
    if not seller.isdigit() or seller == config["user_id"]:
        raise buyer.BuyerError("The seller could not be verified for this purchase.")
    return current_price, seller


def open_purchase_transaction(client, item_id, seller_id, buyer_id):
    """Open one inquiry and bind its transaction to this buyer and listing."""
    from vinted_offer_inquiries import conversation_id

    role = client.account_role

    def check_account():
        checkpoint()
        session = client._verified_session
        if (
            role not in ("buyer", "seller")
            or client.account_role != role
            or not session
            or session[0] != buyer_id
            or (
                role == "seller"
                and not vinted_autobuy.can_submit(
                    client, "POST", "/api/v2/purchases/checkout/build"
                )
            )
        ):
            raise buyer.BuyerError(
                "The purchase account could not be verified. No payment was sent.",
                reason="account_changed",
            )

    item_id = str(item_id)
    if seller_id == buyer_id or not all(
        isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,23}", value)
        for value in (item_id, seller_id, buyer_id)
    ):
        _inquiry_mismatch("request")
    # The selected MSJ account is the buyer on this tap. Use the same
    # verified client for listing, inquiry, checkout and payment. The separate
    # browser setting belongs to outbound seller offers only.
    report("requesting_purchase")
    check_account()
    started = time.monotonic()
    client._purchase_inquiry = True
    try:
        created = client.request(
            "POST",
            "/messaging/main/inquiries",
            {"item_ids": [item_id], "receiver_id": seller_id},
        )
        report("checking_purchase")
        check_account()
        cid = (
            conversation_id(created.get("conversation_id"))
            if isinstance(created, dict)
            else None
        )
        if not cid or (cid.isdigit() and not int(cid)):
            _inquiry_mismatch("conversation_id")
        detail = client.request("GET", f"/messaging/main/conversations/{cid}")
        check_account()
    except buyer.BuyerError as exc:
        checkpoint()
        if exc.status == 404 and exc.reason in (
            "unreadable",
            "http_error",
            "not_confirmed",
        ):
            raise buyer.BuyerError(
                "Vinted could not open the purchase conversation. No payment was sent.",
                status=404,
                reason="inquiry_unavailable",
            ) from None
        raise
    finally:
        client._purchase_inquiry = False

    transaction_id = _checked_purchase_inquiry(
        created, detail, cid, item_id, seller_id, buyer_id
    )
    logger.info(
        "Autobuy inquiry: verified=True elapsed_ms=%.0f",
        (time.monotonic() - started) * 1000,
    )
    return transaction_id


def _inquiry_mismatch(check):
    # Fixed labels only. Conversation bodies can contain private messages.
    logger.info("Autobuy inquiry: verified=False check=%s", check)
    raise buyer.BuyerError(
        "Vinted did not confirm the purchase details for this item. No payment was sent.",
        reason="purchase_unverified",
    )


def _checked_purchase_inquiry(created, detail, cid, item_id, seller_id, buyer_id):
    from vinted_offer_inquiries import conversation_id

    if not isinstance(detail, dict) or conversation_id(detail.get("id")) != cid:
        _inquiry_mismatch("conversation")
    data = detail.get("data")
    others = detail.get("opposite_users")
    if (
        detail.get("conversation_type") != "inquiry"
        or detail.get("allow_reply") is not True
        or not isinstance(data, dict)
        or data.get("current_user_side") != "buyer"
        or not isinstance(others, list)
        or len(others) != 1
        or not isinstance(others[0], dict)
        or not isinstance(others[0].get("data"), dict)
        or str(others[0]["data"].get("id")) != seller_id
    ):
        _inquiry_mismatch("participants")
    items = data.get("items")
    if (
        not isinstance(items, list)
        or len(items) != 1
        or not isinstance(items[0], dict)
        or str(items[0].get("inventory_item_id")) != item_id
        or items[0].get("is_deleted") is not False
    ):
        _inquiry_mismatch("item")
    tx = str(data.get("transaction_id"))
    if not re.fullmatch(r"[1-9][0-9]{0,23}", tx):
        _inquiry_mismatch("transaction")
    for source in (created, detail, data, items[0]):
        for key, expected in (
            ("buyer_id", buyer_id),
            ("seller_id", seller_id),
            ("transaction_id", tx),
        ):
            if key in source and str(source[key]) != expected:
                _inquiry_mismatch("conflicting_ids")
        if any(
            source.get(flag)
            for flag in ("is_paid", "is_reserved", "is_closed", "is_sold", "is_hidden")
        ):
            _inquiry_mismatch("closed")
        if "can_buy" in source and source["can_buy"] is not True:
            _inquiry_mismatch("unavailable")
    return int(tx)


def checkout_link_id(url):
    """Accept only an ordinary, owner-supplied UK transaction checkout link."""
    message = "Paste the existing Vinted UK checkout link, including its purchase and order details."
    if not isinstance(url, str) or len(url) > 2048:
        raise buyer.BuyerError(message)
    try:
        parts = urlsplit(url.strip())
        values = parse_qs(parts.query, keep_blank_values=True, max_num_fields=3)
        if (
            parts.scheme != "https"
            or parts.netloc != "www.vinted.co.uk"
            or parts.path != "/checkout"
            or parts.fragment
            or set(values) != {"purchase_id", "order_id", "order_type"}
            or any(len(value) != 1 for value in values.values())
            or values["order_type"] != ["transaction"]
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", values["purchase_id"][0])
            or not re.fullmatch(r"[0-9]{1,24}", values["order_id"][0])
        ):
            raise ValueError
    except ValueError:
        raise buyer.BuyerError(message) from None
    return values["purchase_id"][0]


def checkout_price_evidence(value):
    """Only fixed labels or verified GBP pennies may appear in diagnostics."""
    if value is None:
        return "absent"
    try:
        return f"GBP:{cents(value)}"
    except buyer.BuyerError:
        return "unreadable"


def checkout_item_evidence(items):
    if not isinstance(items, list):
        return "absent"
    if len(items) > 20:
        return "too_many"
    evidence = []
    for item in items:
        if not isinstance(item, dict):
            evidence.append("unreadable")
            continue
        pricing = item.get("pricing")
        evidence.append(
            {
                "price": checkout_price_evidence(item.get("price")),
                "final": checkout_price_evidence(
                    pricing.get("final_price") if isinstance(pricing, dict) else None
                ),
            }
        )
    return json.dumps(evidence, separators=(",", ":"))


@vinted_autobuy.scoped
def check_checkout(url, *, prepare_test=False):
    """Load a selected existing checkout; never claim or submit a payment."""
    purchase_id = checkout_link_id(url)
    transaction_id = parse_qs(urlsplit(url.strip()).query)["order_id"][0]
    with buyer.exclusive():
        with closing(connection()) as conn:
            submitted = conn.execute(
                "SELECT 1 FROM vinted_buy_attempts WHERE checkout_id=? AND state IN ('paying','unknown','needs_action','paid','payment_failed') LIMIT 1",
                (purchase_id,),
            ).fetchone()
        if submitted:
            raise buyer.BuyerError(
                "This checkout already has a recorded payment attempt. Use its payment-status button or check Vinted; the checkout was not reloaded."
            )
        client = None
        phase = "checking your buyer account"
        try:
            quoted_account = buyer.settings()
            client = buyer.connected_client()
            phase = "loading the existing checkout"
            # Current first-party fetchInitialSingleCheckoutData uses PUT with
            # no options to load a purchase already opened by the owner.
            data = client.request("PUT", f"/api/v2/purchases/{purchase_id}/checkout")
            checkout = data.get("checkout")
            if not isinstance(checkout, dict) or str(checkout.get("id")) != purchase_id:
                raise buyer.BuyerError("Vinted did not confirm this checkout.")
            phase = "selecting your delivery and payment preferences"
            checkout = configure_checkout_choices(client, checkout, quoted_account)
            components = checkout.get("components")
            if not isinstance(components, dict):
                raise buyer.BuyerError(
                    "Vinted did not return readable checkout details."
                )
            summary = components.get("order_summary_v2")
            pay_button = components.get("pay_button_v2")
            if summary is None:
                summary = components.get("order_summary")
            if summary is None and isinstance(pay_button, dict):
                summary = pay_button.get("order_summary_v2")
            total_part = pay_button if pay_button is not None else summary
            if not isinstance(summary, dict) or not isinstance(total_part, dict):
                raise buyer.BuyerError(
                    "Vinted did not return a readable checkout total."
                )
            subtotal_part = summary.get("subtotal")
            amount_part = total_part.get("total")
            presentation = components.get("item_presentation_escrow_v2")
            single = components.get("single_item_presentation")
            logger.info(
                "Autobuy checkout price layout: subtotal=%s total=%s summary_items=%s presentation_items=%s single_payable=%s",
                checkout_price_evidence(
                    subtotal_part.get("price")
                    if isinstance(subtotal_part, dict)
                    else None
                ),
                checkout_price_evidence(
                    amount_part.get("price") if isinstance(amount_part, dict) else None
                ),
                checkout_item_evidence(summary.get("order_items")),
                checkout_item_evidence(
                    presentation.get("order_items")
                    if isinstance(presentation, dict)
                    else None
                ),
                checkout_price_evidence(
                    single.get("payable_amount") if isinstance(single, dict) else None
                ),
            )
            phase = "checking the checkout prices"
            current_item = checkout_item_details(components, summary)
            item = current_item["price"]
            amounts = checkout_amounts(checkout)
            total = amounts["total"]
            logger.info(
                "Autobuy checkout funding: total=GBP:%s payable=GBP:%s wallet_credit=GBP:%s",
                total,
                amounts["payment_due"],
                amounts["wallet_credit"],
            )
            phase = "checking saved delivery and payment choices"
            try:
                # This is a diagnostic validation only. Using its actual total
                # as the ceiling does not authorize any payment or change a budget.
                checkout_prices(checkout, item, total, item_id=current_item["id"])
            except buyer.BuyerError as exc:
                raise buyer.BuyerError(
                    f"Checkout total £{total/100:.2f} including fees and delivery; saved choices need attention: {exc}",
                    reason=exc.reason,
                    status=exc.status,
                ) from None
            logger.info("Autobuy checkout check: result=verified")
            target = (
                f" for {current_item['title'] or 'the selected item'} (item {current_item['id']})"
                if current_item["id"]
                else ""
            )
            message = (
                f"Checkout check passed{target}: item price £{item/100:.2f}; total £{total/100:.2f} including fees and delivery. "
                "Saved delivery and payment choices passed validation. This check does not authorize payment or change any search budget. No payment was submitted."
            )
            if amounts["wallet_credit"]:
                message += (
                    f" Vinted balance contributes £{amounts['wallet_credit']/100:.2f}; "
                    f"the remaining payment is £{amounts['payment_due']/100:.2f}."
                )
            if not prepare_test:
                return message
            current_account = buyer.settings()
            if (
                not current_item["id"]
                or not quoted_account["connected"]
                or not current_account["connected"]
                or current_account["user_id"] != quoted_account["user_id"]
                or choice_preferences(current_account)
                != choice_preferences(quoted_account)
            ):
                raise buyer.BuyerError(
                    "Recheck this checkout with the same saved buyer account."
                )
            choices = checkout_choice_details(checkout)
            quote = {
                "purpose": "vinted_checkout_test_v1",
                "checkout_id": purchase_id,
                "transaction_id": transaction_id,
                "item_id": current_item["id"],
                "buyer_id": current_account["user_id"],
                "item_price": item,
                "total": total,
                "payment_due": amounts["payment_due"],
                "wallet_credit": amounts["wallet_credit"],
                "created": time.time(),
                "preferences": choice_preferences(current_account),
                "choices": choices["signature"],
            }
            return {
                "message": message,
                "title": current_item["title"] or "Selected test item",
                "item_id": current_item["id"],
                "item_price": item,
                "total": total,
                "payment_due": amounts["payment_due"],
                "wallet_credit": amounts["wallet_credit"],
                "pickup_name": choices["pickup_name"],
                "payment_label": choices["payment_label"],
                "token": buyer.encrypt(quote).decode("ascii"),
            }
        except buyer.BuyerError as exc:
            from vinted_buyer_events import record_checkout_failure

            record_checkout_failure(client, exc, phase)
            logger.info(
                "Autobuy checkout check: phase=%s reason=%s http=%s",
                phase,
                exc.reason,
                exc.status,
            )
            http = f" (HTTP {exc.status})" if exc.status else ""
            raise buyer.BuyerError(
                f"Checkout check stopped while {phase}{http}: {exc} No payment was submitted.",
                reason=exc.reason,
                status=exc.status,
            ) from None
        finally:
            if client:
                client.session.close()


@vinted_autobuy.scoped
def saved_browser_info():
    with closing(connection()) as conn:
        info = json.loads(
            conn.execute(
                f"SELECT browser_info FROM {account_table('vinted_buyer')} WHERE id=1"
            ).fetchone()[0]
        )
    if not isinstance(info, dict) or not info:
        raise buyer.BuyerError(
            "Save the buyer settings from your browser before using Autobuy."
        )
    return info


def pending_payment(item_id, paid, *, watch=None):
    action_url = payment_action_url(paid)
    if paid["payment"]["status"] == "requires_action":
        state = "needs_action"
        message = "Open the original checkout to finish its verification. Approve in your banking app if prompted."
    else:
        state = "paying"
        if watch is None:
            with closing(connection()) as conn:
                if not conn.execute("SELECT 1 FROM vinted_payment_watch WHERE item_id=?", (item_id,)).fetchone():
                    state = "unknown"
        message = "Payment is processing. Check the status here without tapping Autobuy again."
    if watch is None:
        saved = result(item_id)
        if saved and (saved["state"], saved["message"], saved["action_url"]) == (state, message, action_url):
            return
    record(item_id, state, message, action_url=action_url, watch=watch)


@timed_operation("payment_result_save")
def record_payment_result(item_id, paid, total, *, watch):
    status = (paid.get("payment") or {}).get("status")
    if status in ("success", "completed"):
        record(item_id, "paid", f"Paid £{total/100:.2f}. Check your Vinted purchases.")
    elif status in ("pending", "preparing", "requires_action"):
        pending_payment(item_id, paid, watch=watch)
    elif status in ("failure", "failed"):
        record(
            item_id,
            "payment_failed",
            "Vinted reported a failed payment. Check the purchase in Vinted before trying again there.",
        )
    else:
        record(
            item_id,
            "unknown",
            "Payment result is unconfirmed. Check your Vinted purchases before doing anything else.",
        )


@vinted_autobuy.scoped
def buy_checkout_quote(token, *, alert_row=None):
    """Explicit one-off test using a checked item and its quoted all-in ceiling."""
    from vinted_telegram_review import approved_token, restricted

    if restricted() and alert_row is None:
        raise buyer.BuyerError(
            "Use Autobuy on the specifically approved Telegram alert. No payment was sent.",
            reason="item_approval_required",
        )
    message = "Prepare a fresh test checkout before buying. No payment was sent."
    if not isinstance(token, str) or not 100 <= len(token) <= 8192:
        raise buyer.BuyerError(message)
    try:
        quote = buyer.decrypt(token.encode("ascii"))
    except (buyer.BuyerError, UnicodeError):
        raise buyer.BuyerError(message) from None
    if (
        not isinstance(quote, dict)
        or quote.get("purpose") != "vinted_checkout_test_v1"
        or not isinstance(quote.get("checkout_id"), str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", quote["checkout_id"])
        or not isinstance(quote.get("item_id"), str)
        or not re.fullmatch(r"[0-9]{1,24}", quote["item_id"])
        or not isinstance(quote.get("buyer_id"), str)
        or not re.fullmatch(r"[0-9]{1,24}", quote["buyer_id"])
        or not isinstance(quote.get("transaction_id"), str)
        or not re.fullmatch(r"[0-9]{1,24}", quote["transaction_id"])
        or type(quote.get("total")) is not int
        or type(quote.get("item_price")) is not int
        or not 0 < quote["item_price"] <= quote["total"] <= 100000000
        or type(quote.get("created")) not in (float, int)
        or not 0 <= time.time() - quote["created"] <= 1800
    ):
        raise buyer.BuyerError(message)
    funding_fields = {"payment_due", "wallet_credit"} & set(quote)
    if funding_fields and (
        len(funding_fields) != 2
        or any(type(quote[key]) is not int or quote[key] < 0 for key in funding_fields)
        or quote["payment_due"] + quote["wallet_credit"] != quote["total"]
    ):
        raise buyer.BuyerError(message)
    item_id, purchase_id = quote["item_id"], quote["checkout_id"]
    report("waiting")
    with buyer.exclusive(wait_seconds=45), _purchase_slot():
        checkpoint()
        saved = result(item_id)
        control = purchase_control()
        if (
            saved
            and saved["state"] == "cancelled"
            and control
            and saved["updated"] >= control.started
        ):
            return saved
        if saved and saved["state"] == "closed":
            return saved
        config = buyer.settings()
        limits = None
        if alert_row is not None:
            if restricted() and approved_token(alert_row) != token:
                raise buyer.BuyerError(
                    "The item approval changed. Review again. No payment was sent."
                )
            if str(alert_row["item_id"]) != item_id:
                raise buyer.BuyerError(
                    "The quote belongs to a different alert. No payment was sent."
                )
            config, limits = ready(alert_row)
            alert_price = alert_item_price(alert_row)
            if quote["item_price"] > alert_price:
                raise buyer.BuyerError(
                    "The item price increased after its alert. No payment was sent.",
                    reason="price_increased",
                )
            check_item_limits(quote["item_price"], limits, alert_row["query_id"])
        if (
            not config["connected"]
            or not config["enabled"]
            or config["user_id"] != quote["buyer_id"]
            or choice_preferences(config) != quote.get("preferences")
        ):
            raise buyer.BuyerError(
                "Prepare a fresh test with Autobuy enabled and your current buyer preferences. No payment was sent."
            )
        with closing(connection()) as conn:
            submitted = conn.execute(
                "SELECT item_id FROM vinted_buy_attempts WHERE checkout_id=? AND state IN ('paying','unknown','needs_action','paid','payment_failed') LIMIT 1",
                (purchase_id,),
            ).fetchone()
        if submitted:
            if submitted["item_id"] == item_id:
                return result(item_id)
            raise buyer.BuyerError(
                "This checkout already has a payment attempt. Check Vinted before doing anything else."
            )
        guard_new_payment(item_id)
        if not claim({"item_id": item_id}, recover_preparing=True):
            return result(item_id)
        client = None
        payment_started = False
        phase = "checking your buyer account"
        try:
            report("checking_account")
            checkpoint()
            client = buyer.connected_client()
            checkpoint()
            record(
                item_id,
                "preparing",
                "Checking the quoted test checkout",
                checkout_id=purchase_id,
            )
            phase = "checking the quoted checkout"
            report("loading_choices")
            checkpoint()
            data = client.request("PUT", f"/api/v2/purchases/{purchase_id}/checkout")
            checkout = data.get("checkout")
            if not isinstance(checkout, dict) or str(checkout.get("id")) != purchase_id:
                raise buyer.BuyerError("Vinted did not confirm the selected checkout.")
            phase = "confirming your delivery and payment preferences"
            report("selecting_delivery")
            checkpoint()
            checkout = configure_checkout_choices(
                client, checkout, config, shipping_maximum=limits.shipping_maximum if limits else None
            )
            if checkout_choice_details(checkout)["signature"] != quote.get("choices"):
                raise buyer.BuyerError(
                    "The quoted delivery or payment choice changed. Prepare a fresh test before buying."
                )
            maximum = quote["total"]
            if alert_row is not None:
                limits = limits.restrict(vinted_budget.purchase_limits(alert_row))
                check_item_limits(quote["item_price"], limits, alert_row["query_id"])
                if limits.total_maximum is not None:
                    maximum = min(maximum, limits.total_maximum)
            total = checkout_prices(
                checkout, quote["item_price"], maximum, item_id=item_id
            )
            funding = checkout_amounts(checkout)
            if (
                funding_fields
                and (
                    funding["wallet_credit"] != quote["wallet_credit"]
                    or funding["payment_due"] > quote["payment_due"]
                )
            ) or (not funding_fields and funding["wallet_credit"]):
                raise buyer.BuyerError(
                    "The balance credit or remaining payment changed. Prepare a fresh checkout before buying. No payment was sent."
                )
            current = buyer.settings()
            if (
                not current["connected"]
                or not current["enabled"]
                or current["user_id"] != quote["buyer_id"]
                or choice_preferences(current) != quote["preferences"]
                or not 0 <= time.time() - quote["created"] <= 1800
            ):
                raise buyer.BuyerError(
                    "The buyer settings changed or the approval expired before payment. Review again."
                )
            info = saved_browser_info()
            guard_new_payment(item_id)
            with payment_gate():
                if restricted() and (alert_row is None or approved_token(alert_row) != token):
                    raise buyer.BuyerError(
                        "The item approval changed. Review again. No payment was sent."
                    )
                record(
                    item_id,
                    "paying",
                    "Payment submitted; awaiting Vinted confirmation",
                    total=total,
                    buyer_id=current["user_id"],
                    transaction_id=quote.get("transaction_id"),
                    payment_settings=(quote["preferences"], info),
                    watch=((alert_row or {}).get("title"), funding["payment_due"]),
                )
            payment_started = True
            phase = "submitting payment"
            report("submitting_payment")
            paid = client.request(
                "POST",
                f"/api/v2/purchases/{purchase_id}/checkout/payment",
                {
                    "checksum": checkout["checksum"],
                    "payment_options": {"browser_info": info},
                },
            )
            record_payment_result(item_id, paid, total, watch=((alert_row or {}).get("title"), funding["payment_due"]))
            if result(item_id)["state"] == "paid":
                from vinted_buyer_events import clear_checkout_failure

                clear_checkout_failure(client)
        except Exception as exc:  # noqa: BLE001 -- preserve uncertain payments
            from vinted_buyer_events import record_checkout_failure

            record_checkout_failure(client, exc, phase, payment_started=payment_started)
            logger.info(
                "Autobuy test stopped: phase=%s error_type=%s",
                phase,
                type(exc).__name__,
            )
            if payment_started:
                outcome = "Payment result is unconfirmed. Check Vinted before retrying."
            elif isinstance(exc, buyer.BuyerError):
                http = f" (HTTP {exc.status})" if exc.status else ""
                outcome = f"Test purchase stopped while {phase}{http}: {exc} No payment was sent."
            else:
                outcome = (
                    f"Unexpected checkout error while {phase}. No payment was sent."
                )
            record(
                item_id,
                (
                    "unknown"
                    if payment_started
                    else (
                        "cancelled"
                        if getattr(exc, "reason", None) == "cancelled"
                        else "failed_before_payment"
                    )
                ),
                outcome,
            )
        finally:
            if client:
                client.session.close()
        return result(item_id)


@vinted_autobuy.scoped
def check_listing(item_id):
    """Owner-triggered preflight; no claim, conversation, checkout or payment."""
    item_id = str(item_id)
    if not item_id.isascii() or not item_id.isdigit() or len(item_id) > 24:
        raise buyer.BuyerError("Choose an existing Vinted purchase attempt to check.")
    with closing(connection()) as conn:
        row = conn.execute(
            "SELECT o.* FROM alert_outbox o JOIN vinted_buy_attempts a ON a.item_id=o.item_id WHERE o.item_id=? AND o.platform='vinted'",
            (item_id,),
        ).fetchone()
    if row is None:
        raise buyer.BuyerError("This Vinted alert is no longer available to check.")
    row = dict(row)
    if urlsplit(row["url"]).hostname != "www.vinted.co.uk" or row["currency"] != "GBP":
        raise buyer.BuyerError("Autobuy currently supports UK Vinted listings in GBP.")
    with buyer.exclusive():
        client = None
        phase = "checking your buyer account"
        try:
            config, limits = ready(row)
            client = buyer.connected_client()
            phase = "checking the listing"
            price, _ = verified_listing(client, row, config, limits)
            logger.info("Autobuy listing check: item=%s result=verified", item_id)
            if limits.shipping_maximum is not None:
                return (
                    f"Listing check passed at £{price/100:.2f}. Your item limit is the alerted £{alert_item_price(row)/100:.2f}. "
                    f"Autobuy checks for shipping up to £{limits.shipping_maximum/100:.2f} at checkout."
                )
            if limits.total_maximum is not None:
                limit_text = f"maximum total £{limits.total_maximum/100:.2f}"
            elif limits.item_maximum is not None:
                limit_text = f"URL maximum item price £{limits.item_maximum/100:.2f}; fees and delivery are added at checkout"
            else:
                limit_text = (
                    "alerted item price; fees and delivery are added at checkout"
                )
            return (
                f"Listing check passed: item £{price/100:.2f}; search #{row['query_id']} {limit_text}. "
                "Delivery, fees and saved payment choices still need verification at checkout. No checkout or payment was created."
            )
        except buyer.BuyerError as exc:
            logger.info(
                "Autobuy listing check: item=%s phase=%s reason=%s http=%s",
                item_id,
                phase,
                exc.reason,
                exc.status,
            )
            status = f" (HTTP {exc.status})" if exc.status else ""
            raise buyer.BuyerError(
                f"Listing check stopped while {phase}{status}: {exc} No checkout or payment was created.",
                reason=exc.reason,
                status=exc.status,
            ) from None
        finally:
            if client:
                client.session.close()


@timed_operation("purchase")
@vinted_autobuy.scoped
def buy(row, *, progress=None):
    """Run the unchanged authorised purchase once with optional stage feedback."""
    with bind_progress(progress):
        try:
            checkpoint()
            return _buy(row)
        except buyer.BuyerError as exc:
            if exc.reason != "cancelled":
                raise
            # A stop while waiting for the account lock has no claimed attempt
            # to overwrite. It is still persisted on the exact Telegram card.
            return {"state": "cancelled", "message": STOPPED, "reason": "cancelled"}


def _buy(row):
    item_id = str(row["item_id"])
    host = urlsplit(row["url"]).hostname
    if not item_id.isdigit() or host != "www.vinted.co.uk" or row["currency"] != "GBP":
        raise buyer.BuyerError("Autobuy currently supports UK Vinted listings in GBP.")
    saved = result(item_id)
    if saved and saved["state"] == "closed":
        return saved
    from vinted_telegram_review import approved_token, restricted

    if restricted():
        return buy_checkout_quote(approved_token(row), alert_row=row)
    # Keep a Telegram tap queued during a bounded session renewal, rather than
    # making the owner tap again. Maintenance itself never waits on a purchase.
    report("waiting")
    with buyer.exclusive(wait_seconds=45), _purchase_slot():
        checkpoint()
        saved = result(item_id)
        control = purchase_control()
        if (
            saved
            and saved["state"] == "cancelled"
            and control
            and saved["updated"] >= control.started
        ):
            return saved
        config, limits = ready(row)
        initial_preferences = choice_preferences(config)
        guard_new_payment(item_id)
        if not claim(row, recover_preparing=True):
            return result(item_id)
        client = None
        payment_started = False
        phase = "checking your buyer account"
        reason = None
        try:
            report("checking_account")
            checkpoint()
            client = buyer.connected_client()
            checkpoint()
            phase = "checking the listing"
            report("checking_item")
            checkpoint()
            current_price, seller = verified_listing(client, row, config, limits)
            phase = "preparing the purchase"
            checkpoint()
            transaction_id = open_purchase_transaction(
                client, item_id, seller, config["user_id"]
            )
            phase = "building the checkout"
            report("opening_checkout")
            checkpoint()
            built = client.request(
                "POST",
                "/api/v2/purchases/checkout/build",
                {"purchase_items": [{"id": transaction_id, "type": "transaction"}]},
            )
            checkout = built.get("checkout") or {}
            purchase_id = str(checkout.get("id") or "")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", purchase_id):
                raise buyer.BuyerError("Vinted did not return a valid checkout.")
            record(
                item_id,
                "preparing",
                "Checking the final price and your saved delivery choice",
                checkout_id=purchase_id,
            )
            phase = "loading delivery and payment choices"
            report("loading_choices")
            checkpoint()
            mode = _pickup_refresh_mode(
                checkout, item_id, current_price, initial_preferences
            )
            logger.info("Autobuy checkout refresh: mode=%s", mode)
            if mode != "combined":
                updated = client.request(
                    "PUT",
                    f"/api/v2/purchases/{purchase_id}/checkout",
                    {"components": _checkout_components()},
                )
                checkout = updated.get("checkout") or {}
                if str(checkout.get("id")) != purchase_id:
                    raise buyer.BuyerError(
                        "Vinted returned a different checkout. No payment was sent."
                    )
                try:
                    from copy import deepcopy

                    from vinted_checkout_diagnostics import observe_build

                    # Observe isolated snapshots only; optional evidence never
                    # removes this load or changes the live payment checksum.
                    observe_build(
                        deepcopy(built.get("checkout")),
                        deepcopy(checkout),
                        item_id=item_id,
                        item_price=current_price,
                        maximum=limits.total_maximum,
                    )
                except Exception:  # noqa: BLE001,S110 -- diagnostics cannot affect buying
                    pass
            phase = "checking the final total and delivery choice"
            # Read the current controls again immediately before payment.
            current = buyer.settings()
            if not current["enabled"] or not current["connected"]:
                raise buyer.BuyerError("Autobuy was disabled before payment.")
            if (
                current["user_id"] != config["user_id"]
                or choice_preferences(current) != initial_preferences
            ):
                raise buyer.BuyerError(
                    "Your buyer account or preferences changed before payment."
                )
            report("selecting_delivery")
            checkpoint()
            checkout = configure_checkout_choices(
                client,
                checkout,
                config,
                shipping_maximum=limits.shipping_maximum,
                refresh_with_pickup=mode == "combined",
            )
            current = buyer.settings()
            if (
                not current["enabled"]
                or not current["connected"]
                or current["user_id"] != config["user_id"]
                or choice_preferences(current) != initial_preferences
            ):
                raise buyer.BuyerError(
                    "Your buyer account or preferences changed before payment."
                )
            limits = limits.restrict(vinted_budget.purchase_limits(row))
            check_item_limits(current_price, limits, row["query_id"])
            alert_ceiling = alert_item_price(row) if limits.shipping_maximum is not None else None
            total = checkout_prices(
                checkout, current_price, limits.total_maximum, item_id=item_id, alert_price_limit=alert_ceiling
            )
            payment_due = checkout_amounts(checkout)["payment_due"]
            info = saved_browser_info()
            guard_new_payment(item_id)
            with payment_gate():
                record(
                    item_id,
                    "paying",
                    "Payment submitted; awaiting Vinted confirmation",
                    total=total,
                    buyer_id=current["user_id"],
                    transaction_id=str(transaction_id),
                    payment_settings=(initial_preferences, info),
                    watch=(row.get("title"), payment_due),
                )
            payment_started = True
            phase = "submitting payment"
            report("submitting_payment")
            paid = client.request(
                "POST",
                f"/api/v2/purchases/{purchase_id}/checkout/payment",
                {
                    "checksum": checkout["checksum"],
                    "payment_options": {"browser_info": info},
                },
            )
            record_payment_result(item_id, paid, total, watch=(row.get("title"), payment_due))
            if result(item_id)["state"] == "paid":
                from vinted_buyer_events import clear_checkout_failure

                clear_checkout_failure(client)
        except buyer.BuyerError as exc:
            from vinted_buyer_events import record_checkout_failure

            record_checkout_failure(client, exc, phase, payment_started=payment_started)
            reason = exc.reason
            message = str(exc)
            if reason in buyer.AUTH_REASONS:
                http = f" (HTTP {exc.status})" if isinstance(exc.status, int) else ""
                message = f"Autobuy stopped while {phase}{http}: {message}"
            if not payment_started and "No payment" not in message:
                message += " No payment was sent."
            logger.info(
                "Autobuy stopped item=%s search=%s phase=%s reason=%s http=%s",
                item_id,
                row.get("query_id"),
                phase,
                reason,
                exc.status,
            )
            record(
                item_id,
                (
                    "unknown"
                    if payment_started
                    else (
                        "cancelled"
                        if getattr(exc, "reason", None) == "cancelled"
                        else "failed_before_payment"
                    )
                ),
                (
                    "Payment result is unconfirmed. Check Vinted before retrying."
                    if payment_started
                    else message
                ),
            )
        except Exception as exc:  # noqa: BLE001 -- preserve uncertain payments
            reason = "unexpected_error"
            logger.warning(
                "Autobuy error item=%s phase=%s error=%s",
                item_id,
                phase,
                type(exc).__name__,
            )
            record(
                item_id,
                (
                    "unknown"
                    if payment_started
                    else (
                        "cancelled"
                        if getattr(exc, "reason", None) == "cancelled"
                        else "failed_before_payment"
                    )
                ),
                (
                    "Payment result is unconfirmed. Check Vinted before retrying."
                    if payment_started
                    else f"Unexpected checkout error while {phase}. No payment was sent."
                ),
            )
        finally:
            if client:
                client.session.close()
        return dict(result(item_id), reason=reason)


def reconciliation_unverified(saved, stage):
    """Keep durable submission state unchanged when a status cannot be bound."""
    logger.info("Autobuy payment reconciliation: stage=%s outcome=unverified", stage)
    return dict(
        saved,
        message=(
            "The existing payment result could not be verified for this item and "
            "buyer. Check your Vinted purchases before doing anything else. "
            "No payment was submitted again."
        ),
        reconciliation_stage=stage,
        reconciliation_outcome="unverified",
    )


def transaction_binding(transaction, transaction_id, item_id, buyer_id):
    """Only explicit first-party transaction identities establish order binding."""
    if not isinstance(transaction, dict):
        return False
    owner = transaction.get("buyer")
    item = transaction.get("item")
    owners = [
        value
        for value in (
            transaction.get("buyer_id"),
            owner.get("id") if isinstance(owner, dict) else None,
        )
        if value is not None
    ]
    items = [
        value
        for value in (
            transaction.get("item_id"),
            item.get("id") if isinstance(item, dict) else None,
        )
        if value is not None
    ]
    return (
        str(transaction.get("id", "")) == transaction_id
        and bool(owners)
        and all(
            type(value) in (str, int) and str(value) == buyer_id for value in owners
        )
        and bool(items)
        and all(type(value) in (str, int) and str(value) == item_id for value in items)
    )


@vinted_autobuy.reconciliation
def check_payment(item_id, *, verify_paid=False):
    """Read an existing bound order/payment; never create or replay payment."""
    with buyer.exclusive():
        saved = result(item_id)
        checkable = ("paying", "unknown", "needs_action") + (
            ("paid",) if verify_paid else ()
        )
        if not saved or saved["state"] not in checkable:
            return saved
        purchase_id = saved.get("checkout_id")
        if not isinstance(purchase_id, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]{1,100}", purchase_id
        ):
            return reconciliation_unverified(saved, "checkout_reference_missing")
        transaction_id = saved.get("transaction_id")
        buyer_id = saved.get("buyer_id")
        if (
            not isinstance(transaction_id, str)
            or not re.fullmatch(r"[0-9]{1,24}", transaction_id)
            or not isinstance(buyer_id, str)
            or not re.fullmatch(r"[0-9]{1,24}", buyer_id)
            or not re.fullmatch(r"[0-9]{1,24}", str(item_id))
        ):
            # Legacy attempts did not save this provenance. Do not guess an
            # order ID or claim that an unrelated payment status is this order.
            return reconciliation_unverified(saved, "attempt_binding_missing")
        if buyer.settings()["user_id"] != buyer_id:
            return reconciliation_unverified(saved, "buyer_account_changed")
        stage = "buyer_identity"
        client = buyer.connected_client(solve_challenges=False)
        try:
            stage = "bound_transaction"
            data = client.request("GET", "/api/v2/transactions/" + transaction_id)
            transaction = data.get("transaction")
            if not transaction_binding(
                transaction, transaction_id, str(item_id), buyer_id
            ):
                return reconciliation_unverified(
                    saved, "transaction_binding_unverified"
                )
            from vinted_telegram_review import existing_checkout_reference

            if existing_checkout_reference(transaction, transaction_id) != purchase_id:
                return reconciliation_unverified(saved, "checkout_binding_unverified")
            if transaction.get("is_paid") is True:
                total = saved.get("total")
                record(
                    item_id,
                    "paid",
                    (
                        f"Vinted confirmed this order paid: £{total/100:.2f}. Check your purchases."
                        if type(total) is int
                        else "Vinted confirmed this order paid. Check your purchases."
                    ),
                )
                logger.info(
                    "Autobuy payment reconciliation: stage=bound_transaction outcome=paid"
                )
                return dict(
                    result(item_id),
                    reconciliation_stage="bound_transaction",
                    reconciliation_outcome="verified",
                )
            stage = "bound_payment"
            data = client.request(
                "GET", f"/api/v2/purchases/{purchase_id}/checkout/payment"
            )
            payment = data.get("payment")
            if not isinstance(payment, dict):
                return reconciliation_unverified(saved, "payment_response_unverified")
            status = payment.get("status")
            if status in ("success", "completed"):
                if transaction.get("is_paid") is False:
                    return reconciliation_unverified(saved, "payment_order_disagree")
                total = saved.get("total")
                record(
                    item_id,
                    "paid",
                    (
                        f"Paid £{total/100:.2f}. Check your Vinted purchases."
                        if type(total) is int
                        else "Vinted confirmed payment. Check your purchases."
                    ),
                )
            elif status in ("failure", "failed"):
                record(
                    item_id,
                    "payment_failed",
                    "Vinted reports that payment failed. Check your Vinted purchases before buying again.",
                )
            elif status in ("pending", "preparing", "requires_action"):
                pending_payment(item_id, data)
            else:
                return reconciliation_unverified(saved, "payment_status_unverified")
            logger.info(
                "Autobuy payment reconciliation: stage=bound_payment outcome=%s",
                result(item_id)["state"],
            )
            return dict(
                result(item_id),
                reconciliation_stage="bound_payment",
                reconciliation_outcome="verified",
            )
        except buyer.BuyerError as exc:
            logger.info(
                "Autobuy payment reconciliation: stage=%s outcome=unverified http=%s reason=%s",
                stage,
                exc.status,
                exc.reason,
            )
            raise
        finally:
            client.session.close()


def feedback_buttons(row, feedback=None):
    if not feedback:
        label = "Autobuy"
        if vinted_budget.tap_shipping_maximum() is not None:
            label = "Autobuy · shipping under £5"
        return [[InlineKeyboardButton(label, callback_data="buy:click")]]
    state = feedback.get("state")
    reason = feedback.get("reason")
    label = {
        "in_progress": "Autobuy running · latest stage",
        "stopping": "Stopping autobuy…",
        "cancelled": "Autobuy cancelled · no payment sent",
        "setup_required": "Autobuy needs setup · see why",
        "failed_before_payment": "Autobuy stopped · see why",
        "paid": "Paid ✓ · details",
        "needs_action": "Bank / payment confirmation needed",
        "unknown": "Payment unconfirmed · check details",
        "paying": "Payment submitted · check details",
        "preparing": "Preparing purchase · details",
        "payment_failed": "Payment failed · check details",
        "owner_resolution_recorded": "Your purchase choice saved · details",
        "closed": "Alert closed · details",
    }.get(state, "Autobuy status · details")
    if state in ("setup_required", "failed_before_payment"):
        label = {
            "budget_missing": f"No total budget on search #{row.get('query_id')} · details",
            "disabled": "Autobuy is off · details",
            "not_connected": "Buyer not connected · details",
            "renewal_failed": "Session renewal needs checking · details",
            "renewal_cooldown": "Session renewal cooling down · details",
            "renewal_blocked": "Session renewal paused · details",
            "refresh_rejected": "Buyer session needs reconnecting · details",
            "search_inactive": "Search is inactive · details",
            "item_sold": "Already sold · details",
            "item_reserved": "Item reserved · details",
            "item_closed": "Listing closed · details",
            "item_unavailable": "Listing unavailable · details",
            "price_increased": "Item price increased · details",
            "shipping_over_limit": "Shipping costs £5 or more · details",
            "shipping_unverified": "Shipping price unconfirmed · details",
            "total_over_budget": "Over budget with fees & delivery · details",
            "item_over_budget": "Item exceeds total budget · details",
            "item_over_url_limit": "Item exceeds URL price limit · details",
            "url_limit_invalid": "Check search URL price limit · details",
            "budget_invalid": "Check saved total budget · details",
            "earlier_payment_uncertain": "Earlier payment unconfirmed · details",
            "unreadable": "Vinted response unreadable · details",
            "network": "Vinted connection error · details",
            "security_challenge": "Vinted security check required · details",
            "rate_limited": "Vinted cooldown required · details",
            "credentials": "Vinted session expired · details",
            "unexpected_error": "Checkout error · details",
        }.get(reason, label)
    buttons = [[InlineKeyboardButton(label, callback_data="buy:status")]]
    if state in {"setup_required", "failed_before_payment"} and reason in {
        "credentials", "refresh_rejected", "not_connected"
    }:
        from vinted_connection_notices import dashboard_url
        reconnect = dashboard_url(reconnect=True)
        if reconnect:
            buttons.append([InlineKeyboardButton("Check buying account in Telegram", callback_data="finder:reconnect:autobuy"),
                            InlineKeyboardButton("Open Finder ↗", url=reconnect)])
    elif state in {"setup_required", "failed_before_payment"} and reason in {
        "renewal_cooldown", "renewal_blocked", "renewal_failed"
    }:
        buttons.append([InlineKeyboardButton("Check buying account in Telegram", callback_data="finder:reconnect:autobuy")])
    if state in ("in_progress", "stopping", "closed"):
        token = feedback.get("stop_token")
        if (
            state == "in_progress"
            and isinstance(token, str)
            and re.fullmatch(r"[0-9a-f]{16}", token)
        ):
            buttons.append(
                [
                    InlineKeyboardButton(
                        "Stop autobuy", callback_data="buy:stop:" + token
                    )
                ]
            )
        return buttons
    if state == "cancelled":
        buttons.append(
            [InlineKeyboardButton("Retry Autobuy", callback_data="buy:click")]
        )
        return buttons
    if state == "preparing":
        buttons.append(
            [InlineKeyboardButton("Check / resume Autobuy", callback_data="buy:click")]
        )
    elif state in ("setup_required", "failed_before_payment") and reason not in (
        "item_sold",
        "item_closed",
        "security_challenge",
        "earlier_payment_uncertain",
    ):
        buttons.append(
            [InlineKeyboardButton("Retry Autobuy", callback_data="buy:click")]
        )
        base = os.environ.get("DASHBOARD_URL", "").rstrip("/")
        if not base and os.environ.get("RAILWAY_PUBLIC_DOMAIN"):
            base = "https://" + os.environ["RAILWAY_PUBLIC_DOMAIN"]
        parsed = urlsplit(base)
        if parsed.scheme == "https" and parsed.hostname and not parsed.username:
            setup = []
            if str(row.get("query_id", "")).isdigit():
                setup.append(
                    InlineKeyboardButton(
                        f"Search #{row['query_id']} budget ↗",
                        url=base + "/search/" + str(row["query_id"]),
                    )
                )
            setup.append(
                InlineKeyboardButton(
                    "Buyer settings ↗", url=base + "/connections#vinted-buying"
                )
            )
            buttons.append(setup)
    elif state in ("needs_action", "paying") and payment_action_url(
        {"action": {"parameters": {"url": feedback.get("action_url")}}}
    ):
        buttons.append(
            [
                InlineKeyboardButton(
                    "Open payment check ↗", url=feedback["action_url"]
                )
            ]
        )
    elif feedback.get("checkout_id"):
        buttons.append(
            [
                InlineKeyboardButton(
                    "Open Vinted checkout ↗",
                    url=buyer.BASE + "/checkout?purchase_id=" + feedback["checkout_id"],
                )
            ]
        )
    from vinted_owner_controls import buttons as owner_buttons

    buttons.extend(owner_buttons(feedback))
    return buttons


async def show_feedback(bot, query, row, details, card, outcome):
    """Keep the result on this same alert; callback popups are only transient."""
    await show_alert_feedback(bot, query.message, outcome)


def purchase_lock(message_id):
    """Serialize purchases from this alert independently of its photo edits."""
    import photo_cards

    return photo_cards.lock("vinted-purchase", message_id)


async def show_purchase_feedback(bot, message, outcome):
    """Merge the current purchase result after any queued photo or status edit."""
    import photo_cards

    # Purchase handlers take purchase_lock first; UI-only writers never take it.
    # Hold the UI lock only while reloading, merging and displaying this result.
    async with photo_cards.lock("vinted", message.message_id):
        saved = photo_cards.load("vinted", message.message_id)
        updated = outcome.get("updated")
        if saved:
            latest = result(saved[0]["item_id"])
            latest_updated = latest.get("updated") if latest else None
            if (
                outcome.get("state") == "setup_required"
                and latest
                and latest.get("state")
                in (
                    "paying",
                    "unknown",
                    "needs_action",
                    "paid",
                    "payment_failed",
                    "closed",
                )
            ) or (
                type(updated) in (int, float)
                and math.isfinite(updated)
                and type(latest_updated) in (int, float)
                and math.isfinite(latest_updated)
                and latest_updated > updated
                and not (
                    outcome.get("state") == "stopping"
                    and latest.get("state") == "preparing"
                )
            ):
                # A status check may have reconciled payment while the photo
                # edit delayed this display. Its newer durable state wins;
                # ephemeral reasons survive only with the original result.
                outcome = latest
        await show_alert_feedback(bot, message, outcome)
    return outcome


async def show_alert_feedback(bot, message, outcome):
    """Share durable alert feedback between buttons and notification replies."""
    import photo_cards

    saved = photo_cards.load("vinted", message.message_id)
    if not saved:
        return
    row, details, card = saved
    from vinted_owner_controls import with_offer

    outcome = with_offer(row, outcome)
    feedback = {
        key: outcome.get(key)
        for key in (
            "state",
            "message",
            "checkout_id",
            "total",
            "reason",
            "action_url",
            "owner_resolution",
            "stop_token",
        )
    }
    details = dict(details, buy_feedback=feedback)

    def save_feedback():
        with closing(connection()) as conn, conn:
            conn.execute(
                "UPDATE telegram_photo_cards SET details=? WHERE platform='vinted' AND message_id=? AND item_id=?",
                (json.dumps(details), message.message_id, row["item_id"]),
            )

    try:
        # SQLite can wait for a Home writer. Other Telegram callbacks must still run.
        await asyncio.to_thread(save_feedback)
        # Picture and notes controls re-use these details, preserving buy status.
        view = card.get("view", "listing")
        note_page = int(view.split(":")[1]) if view.startswith("notes:") else None
        caption, note_pages = photo_cards.captions(row, details)
        if note_page is not None and note_pages:
            note_page = min(note_page, len(note_pages) - 1)
            view = f"notes:{note_page}"
            caption = photo_cards.notes_caption(details, note_page, note_pages)
        elif note_page is not None:
            note_page, view = None, "listing"
        kwargs = dict(
            chat_id=str(message.chat.id),
            message_id=message.message_id,
            parse_mode="HTML",
            reply_markup=photo_cards.markup(
                row, details, view=view, note_page=note_page
            ),
            **photo_cards.TIMEOUTS,
        )
        try:
            if photo_cards.has_photo(card, details):
                await bot.edit_message_caption(
                    **kwargs, caption=caption, show_caption_above_media=True
                )
            else:
                await bot.edit_message_text(
                    **kwargs,
                    text=caption,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
        photo_cards.after_edit("vinted", message.message_id, view=view)
        photo_cards.control_health("vinted", "success")
        offer = feedback.get("owner_resolution")
        if offer:
            logger.info(
                "Autobuy owner controls displayed alert_item=%s decision_item=%s message_id=%s",
                row["item_id"],
                offer["item_id"],
                message.message_id,
            )
    except TelegramError as exc:
        photo_cards.control_health(
            "vinted", "error", "Could not display Autobuy status"
        )
        logger.warning(
            "Autobuy result display failed item=%s error=%s",
            row["item_id"],
            type(exc).__name__,
        )
        # Never repeat a payment because its Telegram display failed.
    logger.info(
        "Autobuy status item=%s search=%s state=%s",
        row["item_id"],
        row.get("query_id"),
        feedback["state"],
    )


async def callback(update, context):
    import photo_cards
    from vinted_telegram_progress import (
        TelegramProgress,
        active_item,
        active_status,
        show_stop_feedback,
        stop_purchase,
    )

    query = update.callback_query
    chat_id = str(db.get_parameter("telegram_chat_id") or "").strip()
    if (
        not query.message
        or str(query.message.chat.id) != chat_id
        or str(query.from_user.id) != chat_id
        or not chat_id.isdigit()
        or int(chat_id) <= 0
    ):
        await photo_cards.answer(
            query, "Only your private Telegram account can use Autobuy.", alert=True
        )
        return
    photo_cards.control_health("vinted", "click")
    if (getattr(query, "data", "") or "").startswith("buy:resolve:"):
        if getattr(query.message.chat, "type", None) != "private":
            await photo_cards.answer(
                query,
                "Only your private Telegram chat can confirm purchases.",
                alert=True,
            )
            return
        from vinted_owner_controls import handle

        await handle(
            query, context, photo_cards.load("vinted", query.message.message_id)
        )
        return
    saved = photo_cards.recover("vinted", query.message)
    if not saved:
        await photo_cards.answer(
            query,
            "This saved alert is no longer available. Open Recent Finds in your dashboard.",
            alert=True,
        )
        return
    row, details, _card = saved
    previous = result(row["item_id"])
    if (getattr(query, "data", "") or "").startswith("buy:stop:"):
        token = query.data.removeprefix("buy:stop:")
        outcome = stop_purchase(query.message.message_id, row["item_id"], token)
        logger.info("Autobuy stop item=%s state=%s", row["item_id"], outcome["state"])
        if (
            outcome["state"] == "finished"
            and previous
            and previous["state"]
            in ("paying", "unknown", "needs_action", "paid", "payment_failed")
        ):
            outcome["message"] = (
                "Payment has already started or finished, so the bot cannot stop it. Check the result and your Vinted purchases."
            )
        await photo_cards.answer(query, outcome["message"][:190], alert=True)
        if outcome["state"] == "stopping":
            await show_stop_feedback(
                context.bot, query.message, row["item_id"], token, outcome
            )
        elif previous and outcome["state"] == "finished":
            await show_purchase_feedback(context.bot, query.message, previous)
        return
    if (
        getattr(query, "data", "") != "buy:click"
        and getattr(query, "data", "") != "buy:status"
    ):
        return
    if getattr(query, "data", "") == "buy:status":
        stage = active_status(query.message.message_id, row["item_id"], previous)
        if stage:
            await photo_cards.answer(query, stage[:190], alert=True)
            return
        if previous and previous["state"] in ("paying", "unknown", "needs_action"):
            await photo_cards.answer(query, "Checking the payment already submitted…")
            try:
                refreshed = await asyncio.to_thread(check_payment, row["item_id"])
            except buyer.BuyerError as exc:
                refreshed = dict(
                    previous, message="Payment status could not be checked. " + str(exc)
                )
            except Exception:  # noqa: BLE001 -- keep the saved uncertain payment
                refreshed = dict(
                    previous,
                    message="Payment status could not be checked. Check your Vinted purchases before retrying.",
                )
            await show_purchase_feedback(
                context.bot, query.message, refreshed or previous
            )
            return
        feedback = (
            previous
            if previous and previous["state"] != "failed_before_payment"
            else details.get("buy_feedback") or previous
        )
        if feedback and feedback.get("reason") == "earlier_payment_uncertain":
            await show_purchase_feedback(context.bot, query.message, feedback)
        message = (
            feedback.get("message")
            if feedback
            else "Tap Autobuy to check this listing."
        )
        await photo_cards.answer(
            query, (message or "Check your Vinted purchases.")[:190], alert=True
        )
        return
    if active_item(row["item_id"]):
        await photo_cards.answer(
            query,
            "This autobuy is already running. Check its latest status or use Stop autobuy before payment.",
            alert=True,
        )
        return
    logger.info("Autobuy tap item=%s search=%s", row["item_id"], row.get("query_id"))
    if previous and previous["state"] not in (
        "failed_before_payment",
        "preparing",
        "cancelled",
    ):
        await photo_cards.answer(query, previous["message"][:190], alert=True)
        await show_purchase_feedback(context.bot, query.message, previous)
        return
    # Check local setup BEFORE answering the callback. Telegram must receive the
    # reason as its first answer, not a second popup after an acknowledgement.
    try:
        ready(row)
    except buyer.BuyerError as exc:
        log_setup_block(row, exc, source="callback")
        from finder_incidents import queue_buy_failure
        outcome = {"state": "setup_required", "message": str(exc), "reason": exc.reason}
        await queue_buy_failure(row, outcome, getattr(query, "id", None))
        await photo_cards.answer(query, str(exc)[:190], alert=True)
        await show_purchase_feedback(context.bot, query.message, outcome)
        return
    lock = purchase_lock(query.message.message_id)
    if lock.locked():
        await photo_cards.answer(
            query,
            "This autobuy is already running. Use Stop autobuy on its alert to cancel before payment.",
            alert=True,
        )
        return
    async with lock:
        # Another tap may have completed while this callback waited for the
        # same alert. Reuse its durable result rather than start buying again.
        previous = result(row["item_id"])
        if previous and previous["state"] not in (
            "failed_before_payment",
            "preparing",
            "cancelled",
        ):
            await photo_cards.answer(query, previous["message"][:190], alert=True)
            await show_purchase_feedback(context.bot, query.message, previous)
            return
        # Telegram acknowledgement is informational, not purchase permission.
        # Start it alongside the one authorised purchase; a slow popup must not
        # delay the account/listing checks or retry a payment.
        acknowledgement = asyncio.create_task(
            photo_cards.answer(query, "Checking your buyer account…")
        )
        progress = TelegramProgress(context.bot, query.message, row["item_id"])
        try:
            try:
                outcome = await progress.execute(buy, row)
            except buyer.BuyerError as exc:
                log_setup_block(row, exc, source="callback")
                outcome = {
                    "state": "setup_required",
                    "message": str(exc),
                    "reason": exc.reason,
                }
            except Exception as exc:  # noqa: BLE001 -- never retry this purchase
                logger.warning(
                    "Autobuy request failed item=%s error=%s",
                    row["item_id"],
                    type(exc).__name__,
                )
                outcome = result(row["item_id"]) or {
                    "state": "unknown",
                    "message": "The purchase result could not be confirmed. Check your Vinted purchases before trying again.",
                }
            finally:
                await progress.finish()
            if outcome:
                from finder_incidents import queue_buy_failure
                await queue_buy_failure(row, outcome, getattr(query, "id", None))
                await progress.settle(
                    show_purchase_feedback(context.bot, query.message, outcome)
                )
        finally:
            progress.close()
            try:
                await acknowledgement
            except Exception as exc:  # noqa: BLE001 -- UI cannot change purchase state
                logger.warning(
                    "Autobuy acknowledgement failed: error=%s", type(exc).__name__
                )
        if progress.cancelled:
            raise asyncio.CancelledError
