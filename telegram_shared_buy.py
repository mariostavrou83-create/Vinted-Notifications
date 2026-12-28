"""Autobuy on an exact shared alert, using Finder's existing buying account."""

import asyncio
import re
import time
from html import escape

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions
from telegram.error import BadRequest, TelegramError

import photo_cards
import telegram_shared_alerts as shared
import vinted_autobuy
import vinted_buyer as buyer
import vinted_buying as buying
from finder_incidents import queue_buy_failure
from logger import get_logger
from vinted_owner_controls import descriptor
from vinted_progress import STAGE_LABELS
from vinted_telegram_progress import TelegramProgress, active_item, active_status, stop_purchase

logger = get_logger(__name__)
RETRYABLE = {"preparing", "failed_before_payment", "cancelled"}
PROGRESS_HEADING = "<b>Autobuy progress</b>\n"
STOPPING_LABEL = "Stopping Autobuy…"
SLOW_AFTER = 15
SLOW_SUFFIX = " (15s+)"
CONFIRM_PROMPT = (
    "<b>Confirm purchase</b>\nDid you get this item? Choose Yes or No once you know the outcome."
)
DISPLAY_SECTIONS = {
    f"{PROGRESS_HEADING}{escape(label)}{suffix}"
    for label in (*STAGE_LABELS.values(), STOPPING_LABEL)
    for suffix in ("", SLOW_SUFFIX)
} | {CONFIRM_PROMPT}
UNCONFIRMED = {"unknown", "needs_action", "paying"}
RESULT_TEXT = {
    "paid": "Bought with the connected Vinted buying account.",
    "paying": "Finder is checking the payment result.",
    "needs_action": "The account owner needs to finish payment confirmation in the private bot chat.",
    "unknown": "The payment outcome is unconfirmed. Check the options on this alert.",
    "payment_failed": "This payment failed. The account owner can review the result in Finder.",
    "closed": "This purchase is closed.",
    "cancelled": "Autobuy was stopped before payment.",
}
REASON_TEXT = {
    "earlier_payment_uncertain": "An earlier payment is unconfirmed. Tap its status in this group to answer Yes or No, or use /purchase_status in your private Finder chat.",
    "price_increased": "The listing price rose above the alert price.",
    "shipping_over_limit": "Shipping costs £5 or more.",
    "shipping_unverified": "Finder could not confirm the shipping charge.",
    "item_unavailable": "This item is no longer available.",
    "item_sold": "This item has already sold.",
    "item_closed": "This listing is closed or hidden.",
    "item_reserved": "This item is reserved.",
    "purchase_unverified": "Vinted did not confirm the purchase details. No payment was sent.",
    "inquiry_unavailable": "Vinted could not open checkout for this item. No payment was sent.",
    "forbidden": "Vinted declined this request. No payment was sent.",
    "security_challenge": "Vinted requested a security check. No payment was sent.",
    "network": "The connection to Vinted failed before payment. No payment was sent.",
    "rate_limited": "Vinted asked us to wait. No payment was sent.",
    "api_cookie_scope": "The owner needs to reconnect Vinted in Finder. No payment was sent.",
    "search_inactive": "The saved search is no longer active.",
    "disabled": "The account owner has turned off Autobuy.",
}


def status_button(bot):
    return InlineKeyboardButton(
        "Open private purchase status",
        url=f"https://t.me/{bot.username}?start=purchase_status",
    )


def insert_status(body, status, limit=None):
    head, separator, recap = body.rpartition("\n\n")
    if separator and "\nBrand: " in recap and "\nEst. total incl. shipping: " in recap:
        return "\n\n".join((head, status, recap))
    updated = f"{body}\n\n{status}"
    if limit is None or not recap.startswith("Title: "):
        return updated
    overflow = photo_cards.units(photo_cards.plain(updated)) - limit
    if overflow > 0:
        prefix, heading, description = head.partition("\n\n📄 <b>Seller description</b>\n")
        if heading:
            from vinted_native import short

            plain = photo_cards.plain(description)
            space = photo_cards.units(plain) - overflow
            if space > 1:
                snippet = escape(short(plain, space))
                return f"{prefix}{heading}{snippet}\n\n{recap}\n\n{status}"
    return updated


async def callback(update, context):
    received_at = time.monotonic()
    query, group = update.callback_query, shared.current()
    message, sender = query.message, query.from_user
    if (
        not message or not shared.member(group, message.chat, sender)
        or not re.fullmatch(shared.BUY_PATTERN, query.data or "")
    ):
        return
    # Sharing alerts and the separate buying account does not give a partner
    # permission to use MSJ's payment controls, including on old group cards.
    msj = vinted_autobuy.selected()
    if msj and sender.id != group.owner:
        await photo_cards.answer(query, "Only the owner can use MSJ purchase controls.", alert=True)
        return
    row = shared.lookup(group, message.message_id)
    if not row:
        await photo_cards.answer(query, "This shared alert is no longer available.", alert=True)
        return
    item_id = row["item_id"]
    from vinted_alerts import without_legacy_valuation

    key = (group.chat, message.message_id)
    edit_lock = photo_cards.lock("shared-buy", key)
    attempt_lock = buying.purchase_lock(key)
    previous = buying.result(item_id)
    has_photo = bool(getattr(message, "photo", None))
    body = getattr(message, "caption_html" if has_photo else "text_html", None) or ""
    body = without_legacy_valuation("\n\n".join(part for part in body.split("\n\n") if part not in DISPLAY_SECTIONS))

    def authorised():
        # TelegramProgress checks this both before preparation and at payment.
        return (shared.current() == group and vinted_autobuy.selected() == msj
                and (not msj or sender.id == group.owner))

    async def display(state, stop=None, *, stage=None):
        """Render under the alert's edit lock, preserving its original listing text."""
        if not authorised():
            return
        label = STOPPING_LABEL if state == "stopping" else STAGE_LABELS.get(stage)
        if stage and label and time.monotonic() - received_at >= SLOW_AFTER:
            label += SLOW_SUFFIX
        offer = None
        if state in UNCONFIRMED:
            saved = buying.result(item_id)
            if saved:
                state = saved["state"]
            offer = descriptor(saved, from_status=True, shared_group=group)
        section = CONFIRM_PROMPT if offer else ""
        if label:
            section = f"{PROGRESS_HEADING}{escape(label)}"
        limit = 1024 if has_photo else 4096
        candidate = insert_status(body, section, limit) if body and section else ""
        caption_fits = bool(candidate) and photo_cards.units(photo_cards.plain(candidate)) <= limit

        def controls(show_caption):
            button_label = None if show_caption else label
            rows = list(shared.markup(row, state, stop, progress=button_label).inline_keyboard)
            if offer:
                token = offer["token"]
                rows.append((
                    InlineKeyboardButton("Yes, I got it", callback_data=f"shared:resolve:got:{token}"),
                    InlineKeyboardButton("No, I didn't get it", callback_data=f"shared:resolve:miss:{token}"),
                ))
            if state == "needs_action" or (state == "unknown" and not offer):
                rows.append((status_button(context.bot),))
            return InlineKeyboardMarkup(rows)

        kwargs = dict(chat_id=group.chat, message_id=message.message_id, **photo_cards.TIMEOUTS)
        try:
            edited = False
            if body:
                text = candidate if caption_fits else body
                keyboard = controls(caption_fits)
                try:
                    if has_photo:
                        await context.bot.edit_message_caption(
                            **kwargs, caption=text, parse_mode="HTML", reply_markup=keyboard,
                            show_caption_above_media=True,
                        )
                    else:
                        await context.bot.edit_message_text(
                            **kwargs, text=text, parse_mode="HTML", reply_markup=keyboard,
                            link_preview_options=LinkPreviewOptions(is_disabled=True),
                        )
                    edited = True
                except BadRequest as exc:
                    edited = "message is not modified" in str(exc).lower()
            if not edited:
                # Long or unavailable captions can still show the stage on the status button.
                await context.bot.edit_message_reply_markup(
                    **kwargs, reply_markup=controls(False),
                )
        except TelegramError as exc:
            logger.info("Telegram shared purchase display deferred: %s", type(exc).__name__)
        else:
            if stage:
                logger.info("Telegram shared Autobuy stage displayed: stage=%s", stage)
            if offer:
                logger.info("Telegram shared purchase choices displayed")

    async def display_result(state):
        async with edit_lock:
            await display(state)

    if query.data.startswith("shared:stop:"):
        outcome = stop_purchase(key, item_id, query.data.rsplit(":", 1)[1])
        await photo_cards.answer(query, outcome["message"], alert=True)
        if outcome["state"] == "stopping":
            async with edit_lock:
                if active_status(key, item_id, buying.result(item_id)):
                    await display("stopping")
        return
    if query.data.startswith("shared:resolve:"):
        if active_item(item_id) or attempt_lock.locked():
            await photo_cards.answer(query, "Finder is still handling this purchase. Check the alert again shortly.", alert=True)
            return
        async with attempt_lock:
            if not authorised():
                await photo_cards.answer(query, "Purchase access changed. Check this alert again.", alert=True)
                return
            _, _, decision, token = query.data.split(":")
            offer = descriptor(previous, from_status=True, shared_group=group)
            if not offer or token != offer["token"]:
                await photo_cards.answer(query, "The purchase status changed. Check the updated alert.", alert=True)
                await display_result((previous or {}).get("state"))
                return
            try:
                outcome = await asyncio.to_thread(
                    buying.resolve_owned, item_id, offer["updated"], decision,
                    from_purchase_status=True, shared_group=group,
                )
            except buyer.BuyerError as exc:
                await photo_cards.answer(query, str(exc)[:190], alert=True)
                await display_result((buying.result(item_id) or {}).get("state"))
                return
            await photo_cards.answer(query, "Purchase confirmation saved.")
            await display_result(outcome["state"])
            logger.info("Telegram shared purchase confirmation recorded: decision=%s", decision)
        return
    if active_item(item_id) or attempt_lock.locked():
        stage = active_status(key, item_id, previous) if query.data == "shared:status" else None
        await photo_cards.answer(query, stage or "Autobuy is already running for this listing.", alert=True)
        return
    if query.data == "shared:status" or (previous and previous["state"] not in RETRYABLE):
        state = previous["state"] if previous else None
        await photo_cards.answer(query, RESULT_TEXT.get(state, "Check this listing's status in Finder."), alert=True)
        async with edit_lock:
            if not active_item(item_id) and not attempt_lock.locked():
                await display((buying.result(item_id) or {}).get("state"))
        return
    async with attempt_lock:
        role = "owner" if sender.id == group.owner else "partner"
        logger.info("Telegram shared Autobuy tap: role=%s", role)
        progress = TelegramProgress(context.bot, message, item_id, display=display, authorise=authorised)
        # The target is for feedback only. Never time out, retry or replace a
        # purchase when it crosses the threshold, particularly after payment.
        refresh = asyncio.get_running_loop().call_later(
            max(0, SLOW_AFTER - (time.monotonic() - received_at)), progress.refresh_display
        )
        acknowledgement = asyncio.create_task(photo_cards.answer(query, "Checking this listing for Autobuy…"))
        try:
            try:
                outcome = await progress.execute(buying.buy, row)
            except buyer.BuyerError as exc:
                outcome = {"state": "setup_required", "reason": exc.reason, "message": str(exc)}
            except Exception as exc:  # noqa: BLE001 -- consult durable state; never replay payment
                logger.warning("Telegram shared Autobuy stopped: %s", type(exc).__name__)
                outcome = buying.result(item_id) or {"state": "unknown", "message": "Check the payment result in Finder."}
            finally:
                refresh.cancel()
                await progress.finish()
            state = outcome["state"]
            await progress.settle(queue_buy_failure(row, outcome, query.id))
            await progress.settle(display_result(state))
            if state in ("setup_required", "failed_before_payment"):
                text = REASON_TEXT.get(outcome.get("reason"), "Autobuy stopped before payment. The account owner can check Finder for details.")
                if authorised():
                    keyboard = None
                    if outcome.get("reason") == "earlier_payment_uncertain":
                        keyboard = InlineKeyboardMarkup([[status_button(context.bot)]])
                    try:
                        await context.bot.send_message(
                            chat_id=group.chat, text=text, reply_to_message_id=message.message_id,
                            reply_markup=keyboard,
                            disable_notification=True, **photo_cards.TIMEOUTS,
                        )
                    except TelegramError as exc:
                        logger.info("Telegram shared purchase note deferred: %s", type(exc).__name__)
            logger.info(
                "Telegram shared Autobuy outcome: state=%s elapsed_ms=%.0f",
                state, (time.monotonic() - received_at) * 1000,
            )
        finally:
            progress.close()
            await acknowledgement
    if progress.cancelled:
        raise asyncio.CancelledError
