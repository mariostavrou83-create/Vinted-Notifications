"""Native photo alerts with readable captions and in-message example switching."""

import asyncio
import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing
from html import escape, unescape
from weakref import WeakValueDictionary

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    InputMediaPhoto,
)
from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError

import alert_images
import dashboard_store
import db
from logger import get_logger
from search_settings import connection

logger = get_logger(__name__)
TIMEOUTS = {
    "read_timeout": 8,
    "write_timeout": 8,
    "connect_timeout": 3,
    "pool_timeout": 3,
}
_locks = WeakValueDictionary()


def control_health(platform, event, error=""):
    if event not in ("poll", "click", "success", "error"):
        raise ValueError("Unknown control event")
    advisory = event in ("poll", "click")
    try:
        with closing(connection()) as conn:
            previous_timeout = (
                conn.execute("PRAGMA busy_timeout").fetchone()[0] if advisory else None
            )
            try:
                if advisory:
                    # These timestamps never authorize a purchase. Do not hold an
                    # owner callback or Telegram polling behind another writer.
                    conn.execute("PRAGMA busy_timeout=25")
                with conn:
                    conn.execute(
                        "INSERT OR IGNORE INTO telegram_control_health(platform) VALUES (?)",
                        (platform,),
                    )
                    if event != "error":
                        conn.execute(
                            f"UPDATE telegram_control_health SET last_{event}=? WHERE platform=?",
                            (time.time(), platform),
                        )
                    if event in ("success", "error"):
                        conn.execute(
                            "UPDATE telegram_control_health SET error=? WHERE platform=?",
                            (error, platform),
                        )
            finally:
                # connection_scope can lend a connection to another operation.
                # Its critical-write timeout must survive this advisory metric.
                if previous_timeout is not None:
                    conn.execute(f"PRAGMA busy_timeout={int(previous_timeout)}")
    except sqlite3.OperationalError as exc:
        code = getattr(exc, "sqlite_errorcode", None)
        busy = (
            code & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
            if type(code) is int
            else str(exc) in ("database is locked", "database table is locked")
        )
        if not advisory or not busy:
            raise
        # The transaction context has rolled back; skip only this optional
        # timestamp. Success/error reports retain their normal durable writes.


async def enrichment_failures(platform, message_id, *, failed):
    """Count Telegram edit failures independently of marketplace cooldown jobs."""
    async with lock(platform, message_id):
        saved = load(platform, message_id)
        if not saved:
            return 1 if failed else 0
        details = saved[1]
        failures = details.get("telegram_edit_failures", 0) + 1 if failed else 0
        details["telegram_edit_failures"] = failures
        with closing(connection()) as conn, conn:
            conn.execute(
                "UPDATE telegram_photo_cards SET details=? WHERE platform=? AND message_id=?",
                (json.dumps(details), platform, message_id),
            )
        return failures


def cache_key(bot, platform):
    # Telegram file IDs belong to one bot. Rotating a token invalidates its cache.
    return hashlib.sha256(
        (platform + ":" + str(getattr(bot, "token", "offline"))).encode()
    ).hexdigest()


def cached_example(bot, platform, reference_id):
    with closing(connection()) as conn:
        row = conn.execute(
            "SELECT file_id FROM telegram_example_cache WHERE bot_key=? AND reference_id=?",
            (cache_key(bot, platform), reference_id),
        ).fetchone()
    return row[0] if row else None


def cache_example(bot, platform, reference_id, file_id):
    if not reference_id:
        return
    with closing(connection()) as conn, conn:
        if file_id:
            conn.execute(
                """INSERT INTO telegram_example_cache SELECT ?,id,? FROM dashboard_media WHERE id=?
                ON CONFLICT(bot_key,reference_id) DO UPDATE SET file_id=excluded.file_id""",
                (cache_key(bot, platform), file_id, reference_id),
            )
        else:
            conn.execute(
                "DELETE FROM telegram_example_cache WHERE bot_key=? AND reference_id=?",
                (cache_key(bot, platform), reference_id),
            )


async def answer(query, text=None, *, alert=False):
    """A delayed/expired callback acknowledgement must not cancel a valid edit."""
    try:
        await asyncio.wait_for(query.answer(text, show_alert=alert, cache_time=0), 2)
    except (TelegramError, TimeoutError):
        pass


def recover(platform, message):
    saved = load(platform, message.message_id)
    if saved:
        return saved
    with closing(connection()) as conn:
        row = conn.execute(
            "SELECT * FROM alert_outbox WHERE platform=? AND telegram_message_id=?",
            (platform, message.message_id),
        ).fetchone()
    if row:
        import ebay_alerts
        import vinted_alerts

        details = (ebay_alerts if platform == "ebay" else vinted_alerts).get_details(
            dict(row)
        )
        if details:
            record(dict(row), details, message)
            return load(platform, message.message_id)
    return None


async def edit_with_retry(bot, kwargs):
    # Editing the same message is idempotent; never re-send the notification.
    for attempt in range(2):
        try:
            return await bot.edit_message_media(**kwargs)
        except RetryAfter as exc:
            delay = exc.retry_after
            delay = delay.total_seconds() if hasattr(delay, "total_seconds") else delay
            if attempt or delay > 4:
                raise
            await asyncio.sleep(delay + 0.1)
        except BadRequest:
            raise  # Invalid media must be rebuilt, not retried unchanged.
        except NetworkError:
            if attempt:
                raise
            await asyncio.sleep(0.25)


def enabled():
    return db.get_parameter("native_photo_cards") == "1"


def enable():
    with closing(connection()) as conn, conn:
        conn.executemany(
            "INSERT OR REPLACE INTO parameters VALUES (?, '1')",
            [("native_photo_cards",), ("vinted_single_message_alerts",)],
        )


def plain(value):
    return unescape(re.sub(r"<[^>]+>", "", value))


def units(value):
    return len(value.encode("utf-16-le")) // 2


def pages(value, limit=850):
    """Split complete notes without losing characters or splitting an emoji."""
    result, part, length = [], "", 0
    for char in value:
        width = units(char)
        if length + width > limit:
            result.append(part)
            part, length = "", 0
        part += char
        length += width
    return result + [part]


def buy_status_text(details):
    from vinted_native import short

    feedback = details.get("buy_feedback") or {}
    if details.get("platform") == "ebay" or not feedback.get("message"):
        return ""
    heading = (
        "Autobuy progress"
        if feedback.get("state") == "in_progress"
        else "Autobuy result"
    )
    return f"<b>{heading}</b>\n" + escape(short(feedback["message"], 360))


def captions(row, details):
    status = buy_status_text(details)
    reserved = units(plain(status)) + 2 if status else 0
    text, note_pages, recap = _captions(row, details, 1024 - reserved)
    parts = (text, recap, status) if recap.startswith("Title: ") else (text, status, recap)
    return "\n\n".join(part for part in parts if part), note_pages


def notes_caption(details, index, note_pages):
    status = buy_status_text(details)
    return (
        f"<b>Seller description · {index + 1}/{len(note_pages)}</b>\n\n"
        + escape(note_pages[index])
        + ("\n\n" + status if status else "")
    )


def _captions(row, details, limit):
    from vinted_alerts import recap as alert_recap, sections
    from vinted_native import short

    parts = sections(row, details)
    recap = alert_recap(row, details)
    full = "\n\n".join(p for p in parts if p)
    if units(plain(full)) + (units(plain(recap)) + 2 if recap else 0) <= limit:
        return full, [], recap
    notes = "\n\n".join(plain(p) for p in parts[3:] if p)
    note_page_limit = min(850, limit - 80)
    # Preserve all notes via the Full notes pages if the normal caption is too long.
    row = dict(row, title=short(row["title"], 120), price=short(row["price"], 30))
    details = dict(
        details,
        name=short(details.get("name") or row["search_name"], 60),
        brand=short(details.get("brand") or "Not specified", 40),
    )
    base = "\n\n".join(sections(row, details)[:3])
    recap = alert_recap(row, details)
    if recap:
        limit -= units(plain(recap)) + 2
    suffix = "\n\nTap Full description to read more."
    if recap and units(plain(base + suffix)) > limit:
        limit += units(plain(recap))
        row["title"] = short(row["title"], 80)
        details["name"] = short(details["name"], 40)
        details["brand"] = short(details["brand"], 28)
        base = "\n\n".join(sections(row, details)[:3])
        recap = alert_recap(row, details)
        limit -= units(plain(recap))
    if units(plain(base)) + units(notes) + 2 <= limit:
        return base + ("\n\n" + escape(notes) if notes else ""), [], recap
    available = max(0, limit - units(plain(base)) - units(suffix) - 2)
    return (
        base + "\n\n" + (escape(short(notes, available)) if available else "") + suffix,
        pages(notes, limit=note_page_limit),
        recap,
    )


def snapshot_references(row, details):
    """Bind controls to the immutable saved set, never the search's later photos."""
    if "reference_page_ids" not in details:
        reference_id = row.get("reference_id")
        references = (
            dashboard_store.get_reference_pages(reference_id) if reference_id else []
        )
        details["reference_page_ids"] = [photo["id"] for photo in references[:2]]
    return details


def reference_page_ids(row, details):
    saved = details.get("reference_page_ids")
    if isinstance(saved, list):
        return [value for value in saved[:2] if isinstance(value, str) and value]
    # Existing one-page cards stay usable without a new database read.
    return [row["reference_id"]] if row.get("reference_id") else []


def reference_page_index(view, details):
    if view == "examples:1":
        return 1
    if view.startswith("notes:"):
        return int(details.get("active_reference_page", 0) == 1)
    return 0


def has_photo(card, details):
    """A successful edit can lack a new file ID after an accepted-response timeout."""
    return bool(
        card.get("listing_file_id")
        or card.get("example_file_id")
        or details.get("reference_photo_present")
    )


def markup(row, details, *, view="listing", note_page=None):
    marketplace = "eBay" if details.get("platform") == "ebay" else "Vinted"
    buttons = [
        [InlineKeyboardButton("Open " + marketplace + " listing ↗", url=row["url"])]
    ]
    if details.get("payment_reminder") and not (details.get("buy_feedback") or {}).get("owner_resolution"):
        from vinted_owner_controls import reminder_rows

        buttons.extend(reminder_rows(details["payment_reminder"], details.get("platform", "vinted")))
    unguided_home = not row.get("query_id") and (details.get("home_discovery") or {}).get("reason") == "recommendation"
    from vinted_budget import home_cap, tap_shipping_maximum
    cap = home_cap(details) if unguided_home else None
    if marketplace == "Vinted" and cap and tap_shipping_maximum() is None and not details.get("buy_feedback"):
        buttons.append([InlineKeyboardButton(f"Autobuy · max £{cap / 100:.2f} all-in", callback_data="buy:click")])
    elif marketplace == "Vinted" and (not unguided_home or cap or (details.get("buy_feedback") or {}).get("owner_resolution")):
        from vinted_buying import feedback_buttons

        buttons.extend(feedback_buttons(row, details.get("buy_feedback")))
    if len(reference_page_ids(row, details)) > 1:
        initial = reference_page_index(view, details) == 1
        buttons.append(
            [
                InlineKeyboardButton(
                    (
                        "Show initial reference pictures"
                        if initial
                        else "Show additional reference pictures"
                    ),
                    callback_data=f"card:references:{0 if initial else 1}",
                )
            ]
        )
    if row.get("reference_id"):
        buttons.append(
            [
                InlineKeyboardButton("Listing photos", callback_data="card:listing"),
                InlineKeyboardButton("Your examples", callback_data="card:examples"),
            ]
        )
    elif note_page is not None:
        buttons.append(
            [InlineKeyboardButton("Back to listing", callback_data="card:listing")]
        )
    _, note_pages = captions(row, details)
    if note_pages:
        nav = []
        if note_page is None:
            nav.append(InlineKeyboardButton("Full description", callback_data="card:notes:0"))
        else:
            if note_page:
                nav.append(
                    InlineKeyboardButton(
                        "← Previous notes", callback_data=f"card:notes:{note_page - 1}"
                    )
                )
            if note_page + 1 < len(note_pages):
                nav.append(
                    InlineKeyboardButton(
                        "Next notes →", callback_data=f"card:notes:{note_page + 1}"
                    )
                )
        if nav:
            buttons.append(nav)
    return InlineKeyboardMarkup(buttons)


def lock(platform, message_id):
    key = (id(asyncio.get_running_loop()), platform, message_id)
    result = _locks.get(key)
    if result is None:
        result = asyncio.Lock()
        _locks[key] = result
    return result


def load(platform, message_id):
    with closing(connection()) as conn:
        card = conn.execute(
            "SELECT * FROM telegram_photo_cards WHERE platform=? AND message_id=?",
            (platform, message_id),
        ).fetchone()
        if card is None:
            return None
        row = conn.execute(
            "SELECT * FROM alert_outbox WHERE item_id=? AND platform=?",
            (card["item_id"], platform),
        ).fetchone()
        if row is None:
            return None
        details = json.loads(card["details"])
        if details.get("payment_reminder"):
            from vinted_owner_controls import current_reminder

            if not current_reminder(details["payment_reminder"], conn):
                details.pop("payment_reminder", None)
        reference = card["reference_id"]
        # The original notification can reach Telegram while a saved search is
        # attaching its guide. Always present the committed guide on later edits.
        if row["query_id"] and (details.get("home_discovery") or {}).get("reason") == "recommendation":
            bound = conn.execute("SELECT payload FROM vinted_alert_details WHERE item_id=?",
                                 (row["item_id"],)).fetchone()
            if bound:
                details.update(json.loads(bound[0]))
                details.pop("reference_page_ids", None)
                reference = row["reference_id"]
    return dict(row, reference_id=reference, telegram_message_id=message_id), details, dict(card)



def record(row, details, result):
    platform = details.get("platform", "vinted")
    file_id = result.photo[-1].file_id if getattr(result, "photo", None) else None
    details = dict(details)
    snapshot_references(row, details)
    if file_id:
        rendered_count = 1 if details.get("initial_comparison") and platform == "vinted" else 4
        details["rendered_listing_photos"] = details.get("photos", [])[:rendered_count]
    try:
        with closing(connection()) as conn, conn:
            if not conn.execute(
                "SELECT 1 FROM alert_outbox WHERE item_id=? AND platform=?",
                (row["item_id"], platform),
            ).fetchone():
                if platform == "ebay":
                    from ebay_privacy import queue_redaction

                    queue_redaction(conn, result.message_id)
                return False
            conn.execute(
                """INSERT INTO telegram_photo_cards
                (platform,message_id,item_id,reference_id,details,listing_file_id,view)
                VALUES (?,?,?,?,?,?,?)""",
                (
                    platform,
                    result.message_id,
                    row["item_id"],
                    row.get("reference_id"),
                    json.dumps(details),
                    None if details.get("initial_comparison") else file_id,
                    "comparison" if details.get("initial_comparison") else "listing",
                ),
            )
            from alert_delivery import acknowledge_listing

            acknowledge_listing(conn, row, result.message_id)
    except sqlite3.Error:
        # A bookkeeping failure must not resend an already accepted notification.
        logger.exception(
            "Could not record native photo controls for message %s", result.message_id
        )
    return True


def after_edit(
    platform,
    message_id,
    *,
    view,
    file_id=None,
    listing_photos=None,
    reference_id=None,
    reference_ids=None,
):
    with closing(connection()) as conn, conn:
        if not conn.execute(
            "SELECT 1 FROM telegram_photo_cards WHERE platform=? AND message_id=?",
            (platform, message_id),
        ).fetchone():
            if platform == "ebay":
                from ebay_privacy import queue_redaction

                queue_redaction(conn, message_id)
            return
        conn.execute(
            "UPDATE telegram_photo_cards SET view=? WHERE platform=? AND message_id=?",
            (view, platform, message_id),
        )
        if file_id and view != "comparison":
            column = (
                "example_file_id"
                if view in ("examples", "examples:1")
                else "listing_file_id"
            )
            conn.execute(
                f"UPDATE telegram_photo_cards SET {column}=? WHERE platform=? AND message_id=?",
                (file_id, platform, message_id),
            )
        if listing_photos is not None or reference_ids is not None or reference_id:
            saved = conn.execute(
                "SELECT details FROM telegram_photo_cards WHERE platform=? AND message_id=?",
                (platform, message_id),
            ).fetchone()
            details = json.loads(saved[0])
            if view == "comparison" and listing_photos is not None:
                details["reference_photo_present"] = True
                details["initial_comparison"] = True
                if file_id:
                    details["comparison_file_id"] = file_id
            if listing_photos is not None:
                details["rendered_listing_photos"] = listing_photos[:4]
                if view == "listing":
                    details["active_reference_page"] = 0
            if reference_ids is not None:
                details["reference_page_ids"] = reference_ids
            if reference_id:
                details["active_reference_page"] = 1 if view == "examples:1" else 0
                details["reference_photo_present"] = True
                if file_id:
                    details["example_file_id_page"] = details["active_reference_page"]
                    cached = dict(details.get("reference_file_ids") or {})
                    cached[reference_id] = file_id
                    details["reference_file_ids"] = cached
            conn.execute(
                "UPDATE telegram_photo_cards SET details=? WHERE platform=? AND message_id=?",
                (json.dumps(details), platform, message_id),
            )


async def listing_photo(details):
    try:
        return await asyncio.wait_for(
            alert_images.listing_collage(details.get("photos", [])[:4]), 6
        )
    except TimeoutError:
        return None


async def initial_image(row, details, *, require_photo=False):
    """Prepare the original listing or comparison, recording the chosen view."""
    reference = (
        dashboard_store.get_media(row["reference_id"])
        if row.get("reference_id") and details.get("buying_advice") else None
    )
    if reference and details.get("platform", "vinted") == "vinted":
        # The main listing photo and local board are enough for the first alert.
        # The listing button can fetch the entire gallery on demand.
        raw = await listing_photo(dict(details, photos=details.get("photos", [])[:1]))
        if not raw and require_photo and len(details.get("photos", [])) > 1:
            raw = await listing_photo(details)
    else:
        raw = await listing_photo(details)
    if reference and (raw or not require_photo):
        from vinted_native import comparison_image

        raw = await asyncio.to_thread(
            comparison_image, raw, reference["image"], {"platform": details.get("platform")}
        )
        details["initial_comparison"] = True
        details["reference_photo_present"] = True
    return raw


async def send_initial(bot, chat_id, row, details, before_send, *, require_photo=False):
    details = snapshot_references(row, dict(details))
    if details.get("platform") == "ebay":
        from ebay_images import resolve

        await resolve(row, details)
    elif not details.get("photos") and alert_images.safe_listing_photo(
        row.get("photo_url")
    ):
        details["photos"] = [row["photo_url"]]
    if (details.get("fast_saved_alert") or details.get("fast_home_alert")) and not require_photo:
        raw = None  # The durable photo worker adds media to the accepted text.
    else:
        raw = await initial_image(row, details, require_photo=require_photo)
    if raw is None and require_photo:
        raise ValueError("The listing photo is unavailable. Try a newer find.")
    await before_send()
    if row.get("kind") == "listing":
        from vinted_owner_controls import pending_reminder

        offer = pending_reminder(chat_id)
        if offer:
            details["payment_reminder"] = offer
    # Recheck after the download: an eBay deletion may have raced it.
    if details.get("platform") == "ebay":
        with closing(connection()) as conn:
            if not conn.execute(
                "SELECT 1 FROM alert_outbox WHERE item_id=? AND platform='ebay'",
                (row["item_id"],),
            ).fetchone():
                raise TelegramError("Listing removed before photo delivery")
    caption, _ = captions(row, details)
    common = dict(
        chat_id=chat_id,
        parse_mode="HTML",
        reply_markup=markup(row, details),
        **TIMEOUTS,
    )
    if raw:
        result = await bot.send_photo(
            **common,
            photo=InputFile(raw, filename="listing.jpg"),
            caption=caption,
            show_caption_above_media=True,
        )
        if not result.message_id or not result.photo:
            raise TelegramError("Telegram did not confirm the listing photo")
    else:
        from telegram import LinkPreviewOptions

        if (details.get("fast_saved_alert") or details.get("fast_home_alert")) and not row.get("attempts"):
            # Bound only connection setup. Keep the full read/write timeouts
            # and restore the usual connection budget on the next attempt.
            common.update(connect_timeout=1.25, pool_timeout=1.25)
        result = await bot.send_message(
            **common,
            text=caption,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    record(row, details, result)
    logger.info(
        "Photo alert accepted for item %s; message_id=%s; native_photo=%s; reference_comparison=%s",
        row["item_id"],
        result.message_id,
        bool(raw),
        bool(details.get("initial_comparison")),
    )
    return result


async def enrich(bot, chat_id, row, details, before_edit):
    """Add description and any deferred media to the original notification."""
    platform = details.get("platform", "vinted")
    message_id = row["telegram_message_id"]
    saved = load(platform, message_id)
    if not saved:
        return True
    details = dict(saved[1])
    from vinted_gallery import retry_pending

    if not details.get("description_checked") or (
        platform == "vinted" and retry_pending(details)
    ):
        if platform == "ebay":
            from ebay_images import resolve
        else:
            from vinted_gallery import resolve
        await resolve(row, details, include_description=True)
    # Keep the card lock free for immediate Autobuy and view controls during
    # a slow download. Recheck the live card before applying this first image.
    prepared = None
    if (platform == "vinted" and (details.get("fast_saved_alert") or details.get("fast_home_alert"))
            and saved[2]["view"] == "listing" and not has_photo(saved[2], details)
            and (details.get("listing_image_failures", 0) < 3
                 or details.get("listing_image_failure_photos") != details.get("photos", [])[:4])):
        snapshot = dict(details)
        raw = await initial_image(saved[0], snapshot, require_photo=True)
        prepared = (raw, bool(snapshot.get("initial_comparison")))
        # New notifications have priority. Do not lock out controls while
        # waiting behind them. Reload the latest view once the slot is ours.
        await before_edit()
    async with lock(platform, message_id):
        saved = load(platform, message_id)
        if not saved:
            return True
        row, current, card = saved
        # A photo toggle or an Autobuy result may have changed this card while
        # its description loaded. Merge only listing fields into the fresh card.
        for key in (
            "description",
            "description_checked",
            "description_state",
            "photos",
            "gallery_checked",
            "gallery_state",
            "listing_attempts",
            "listing_retry_after",
            "listing_retry_until",
        ):
            if key in details:
                current[key] = details[key]
        details = current
        with closing(connection()) as conn, conn:
            conn.execute(
                "UPDATE telegram_photo_cards SET details=? WHERE platform=? AND message_id=?",
                (json.dumps(details), platform, message_id),
            )
        photos = details.get("photos", [])[:4]
        needs_photo = not card["listing_file_id"] or photos != details.get(
            "rendered_listing_photos", photos
        )
        image_failures = details.get("listing_image_failures", 0)
        if details.get("listing_image_failure_photos") != photos:
            image_failures = 0
        try_image = (
            needs_photo
            and card["view"] == "listing"
            and (platform != "vinted" or image_failures < 3)
        )
        comparison = False
        if try_image and prepared is not None and not has_photo(card, details):
            raw, comparison = prepared
        else:
            raw = await listing_photo(details) if try_image else None
        if platform == "vinted" and try_image:
            details["listing_image_failures"] = image_failures + 1 if raw is None else 0
            details["listing_image_failure_photos"] = photos
            with closing(connection()) as conn, conn:
                conn.execute(
                    "UPDATE telegram_photo_cards SET details=? WHERE platform=? AND message_id=?",
                    (json.dumps(details), platform, message_id),
                )
        if raw is None:
            caption, note_pages = captions(row, details)
            view = card["view"]
            note_page = int(view.split(":")[1]) if view.startswith("notes:") else None
            if note_page is not None and note_pages:
                note_page = min(note_page, len(note_pages) - 1)
                view = f"notes:{note_page}"
                caption = notes_caption(details, note_page, note_pages)
            elif note_page is not None:
                note_page, view = None, "listing"
            if prepared is None:
                await before_edit()
            if load(platform, message_id) is None:
                return True
            kwargs = dict(
                chat_id=chat_id,
                message_id=message_id,
                parse_mode="HTML",
                reply_markup=markup(row, details, view=view, note_page=note_page),
                **TIMEOUTS,
            )
            try:
                if has_photo(card, details):
                    await bot.edit_message_caption(
                        **kwargs, caption=caption, show_caption_above_media=True
                    )
                else:
                    from telegram import LinkPreviewOptions

                    await bot.edit_message_text(
                        **kwargs,
                        text=caption,
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                    )
            except BadRequest as exc:
                if "message is not modified" not in str(exc).lower():
                    raise
            finally:
                # Requeue redaction if a deletion raced an uncertain Telegram edit.
                after_edit(platform, message_id, view=view)
            # Even if an image download fails, finish the readable description
            # instead of leaving "loading" on the text/photo fallback forever.
            return (not needs_photo or card["view"] != "listing") and not (
                platform == "vinted" and retry_pending(details)
            )
        if prepared is None:
            await before_edit()
        if load(platform, message_id) is None:
            return True
        view = "comparison" if comparison else "listing"
        rendered = photos[:1] if comparison else photos
        try:
            result = await bot.edit_message_media(
                chat_id=chat_id,
                message_id=message_id,
                media=InputMediaPhoto(
                    raw,
                    filename="listing.jpg",
                    caption=captions(row, details)[0],
                    parse_mode="HTML",
                    show_caption_above_media=True,
                ),
                reply_markup=markup(row, details),
                **TIMEOUTS,
            )
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
            after_edit(platform, message_id, view=view, listing_photos=rendered)
        else:
            after_edit(
                platform,
                message_id,
                view=view,
                file_id=result.photo[-1].file_id,
                listing_photos=rendered,
            )
        finally:
            if platform == "ebay" and load(platform, message_id) is None:
                from ebay_privacy import queue_redaction

                with closing(connection()) as conn, conn:
                    queue_redaction(conn, message_id)
        return not (platform == "vinted" and retry_pending(details))


async def handle_callback(bot, query, platform, chat_id):
    message = query.message
    if not message or str(message.chat.id) != str(chat_id):
        await answer(query, "This is a private notification bot.", alert=True)
        return
    sender = getattr(query, "from_user", None)
    if getattr(message, "date", None) == 0 or (
        str(chat_id).isdigit() and (sender is None or str(sender.id) != str(chat_id))
    ):
        await answer(query, "This control belongs to the alert owner.", alert=True)
        return
    data = query.data or ""
    if not re.fullmatch(
        r"card:(listing|examples|references:[01]|notes:[0-9]{1,2})", data
    ):
        await answer(query)
        return
    control_health(platform, "click")
    # Acknowledge before taking a message lock or touching the image. Separate
    # messages may proceed concurrently, while taps on one message stay ordered.
    await answer(query)
    async with lock(platform, message.message_id):
        saved = recover(platform, message)
        if not saved:
            await answer(
                query,
                "This saved alert is no longer available. Open Recent Finds in your dashboard.",
                alert=True,
            )
            return
        row, details, card = saved
        view = data[5:]
        target_page = int(view[-1]) if view.startswith("references:") else 0
        if view.startswith("references:"):
            view = "examples:1" if target_page else "examples"
        example_view = view in ("examples", "examples:1")
        reference_ids = reference_page_ids(row, details)
        if example_view and target_page >= len(reference_ids):
            await answer(
                query, "This alert has no additional reference pictures.", alert=True
            )
            return
        if data.startswith("card:references:") and card["view"] == view:
            # Target pages, rather than a blind toggle, make a double tap safe.
            return
        started = time.monotonic()
        try:
            if view.startswith("notes:"):
                index = int(view.split(":")[1])
                note_pages = captions(row, details)[1]
                if index >= len(note_pages):
                    return
                text = notes_caption(details, index, note_pages)
                if load(platform, message.message_id) is None:
                    return
                kwargs = dict(
                    chat_id=chat_id,
                    message_id=message.message_id,
                    parse_mode="HTML",
                    reply_markup=markup(row, details, view=view, note_page=index),
                    **TIMEOUTS,
                )
                if has_photo(card, details):
                    await bot.edit_message_caption(
                        **kwargs, caption=text, show_caption_above_media=True
                    )
                else:
                    from telegram import LinkPreviewOptions

                    await bot.edit_message_text(
                        **kwargs,
                        text=text,
                        link_preview_options=LinkPreviewOptions(is_disabled=True),
                    )
                after_edit(platform, message.message_id, view=view)
                control_health(platform, "success")
                return
            reference_id = reference_ids[target_page] if example_view else None
            file_key = "example_file_id" if example_view else "listing_file_id"
            media = (
                card[file_key]
                if not example_view
                else (
                    (details.get("reference_file_ids") or {}).get(reference_id)
                    or (
                        card[file_key]
                        if details.get("example_file_id_page", 0) == target_page
                        else None
                    )
                )
            )
            if view == "listing" and details.get("photos", [])[:4] != details.get(
                "rendered_listing_photos", details.get("photos", [])[:4]
            ):
                media = None
            if example_view and not media:
                media = cached_example(bot, platform, reference_id)
            if not media:
                if example_view:
                    reference = dashboard_store.get_media(reference_id)
                    # Uploads are already normalized and collaged when saved.
                    media = reference["image"] if reference else None
                else:
                    if platform == "ebay" and not details.get("photos"):
                        from ebay_images import resolve

                        await resolve(row, details)
                    elif not details.get("photos") and alert_images.safe_listing_photo(
                        row.get("photo_url")
                    ):
                        details["photos"] = [row["photo_url"]]
                    media = await listing_photo(details)
            if media is None:
                control_health(
                    platform,
                    "error",
                    (
                        "Example image unavailable"
                        if example_view
                        else "Listing image unavailable"
                    ),
                )
                await answer(
                    query,
                    "The saved image is unavailable. Check this search’s photos in your dashboard.",
                    alert=True,
                )
                return
            if load(platform, message.message_id) is None:
                return
            kwargs = dict(
                chat_id=chat_id,
                message_id=message.message_id,
                media=InputMediaPhoto(
                    media,
                    filename=view + ".jpg",
                    caption=captions(row, details)[0],
                    parse_mode="HTML",
                    show_caption_above_media=True,
                ),
                reply_markup=markup(row, details, view=view),
                **TIMEOUTS,
            )
            try:
                result = await edit_with_retry(bot, kwargs)
            except BadRequest as exc:
                # Cached file IDs can become invalid. Recover from our stored
                # JPEG once; never share file IDs between the two Telegram bots.
                if not isinstance(media, str) or not any(
                    term in str(exc).lower() for term in ("file", "identifier", "media")
                ):
                    raise
                if example_view:
                    cache_example(bot, platform, reference_id, None)
                    reference = dashboard_store.get_media(reference_id)
                    replacement = reference["image"] if reference else None
                else:
                    replacement = await listing_photo(details)
                if not replacement:
                    raise
                kwargs["media"] = InputMediaPhoto(
                    replacement,
                    filename=view + ".jpg",
                    caption=captions(row, details)[0],
                    parse_mode="HTML",
                    show_caption_above_media=True,
                )
                result = await edit_with_retry(bot, kwargs)
            after_edit(
                platform,
                message.message_id,
                view=view,
                file_id=result.photo[-1].file_id,
                listing_photos=details.get("photos", []) if view == "listing" else None,
                reference_id=reference_id,
                reference_ids=reference_ids if example_view else None,
            )
            if example_view:
                cache_example(bot, platform, reference_id, result.photo[-1].file_id)
            control_health(platform, "success")
            logger.info(
                "%s photo control accepted; message_id=%s view=%s elapsed=%.3fs",
                platform,
                message.message_id,
                view,
                time.monotonic() - started,
            )
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
            after_edit(
                platform,
                message.message_id,
                view=view,
                listing_photos=details.get("photos", []) if view == "listing" else None,
                reference_id=reference_ids[target_page] if example_view else None,
                reference_ids=reference_ids if example_view else None,
            )
            control_health(platform, "success")
        finally:
            # An API timeout may still have applied the edit. Re-queue removal
            # if account deletion raced either a successful or uncertain edit.
            if platform == "ebay" and load(platform, message.message_id) is None:
                from ebay_privacy import queue_redaction

                with closing(connection()) as conn, conn:
                    queue_redaction(conn, message.message_id)


async def vinted_callback(update, context):
    await dispatch_callback(
        context.bot,
        update.callback_query,
        "vinted",
        db.get_parameter("telegram_chat_id"),
    )


async def dispatch_callback(bot, query, platform, chat_id):
    try:
        await handle_callback(bot, query, platform, chat_id)
    except Exception as exc:  # noqa: BLE001 -- isolate a failed image from the listener
        control_health(platform, "error", type(exc).__name__)
        logger.warning("%s photo control failed: %s", platform, type(exc).__name__)
        await answer(
            query,
            "Telegram could not update the picture. Please tap the button again.",
            alert=True,
        )


async def poll_ebay_callbacks(bot, chat_id):
    """Long-poll Telegram only; consumes no eBay Browse API calls."""
    offset = None
    tasks = set()
    semaphore = asyncio.Semaphore(6)

    async def dispatch(query):
        async with semaphore:
            await dispatch_callback(bot, query, "ebay", chat_id)

    while True:
        try:
            updates = await bot.get_updates(
                offset=offset,
                timeout=30,
                read_timeout=35,
                allowed_updates=["callback_query"],
            )
            control_health("ebay", "poll")
            for update in updates:
                offset = update.update_id + 1
                if update.callback_query:
                    if len(tasks) >= 32:
                        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    task = asyncio.create_task(dispatch(update.callback_query))
                    tasks.add(task)
                    task.add_done_callback(tasks.discard)
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        except TelegramError:
            control_health("ebay", "error", "Telegram connection will retry")
            logger.warning("eBay photo-control connection will retry")
            await asyncio.sleep(5)


def health_summary():
    from datetime import datetime, timezone

    with closing(connection()) as conn:
        rows = {
            r["platform"]: dict(r)
            for r in conn.execute("SELECT * FROM telegram_control_health")
        }
    result = []
    for platform in ("vinted", "ebay"):
        row = rows.get(platform, {})
        value = row.get("last_success")
        result.append(
            {
                "platform": platform,
                "name": "Vinted" if platform == "vinted" else "eBay",
                "last_success": (
                    datetime.fromtimestamp(value, timezone.utc).strftime(
                        "%d %b %H:%M:%S UTC"
                    )
                    if value
                    else "Not checked yet"
                ),
                "error": row.get("error", ""),
            }
        )
    return result


async def test_controls(platform):
    """Exercise real Telegram media edits on one labelled, owner-requested test."""
    from types import SimpleNamespace

    from telegram import Bot

    import vinted_alerts

    with closing(connection()) as conn:
        saved = conn.execute(
            "SELECT * FROM alert_outbox WHERE platform=? AND reference_id IS NOT NULL ORDER BY found_at DESC LIMIT 1",
            (platform,),
        ).fetchone()
    if not saved:
        raise ValueError("A recent alert with example photos is needed for this test.")
    row = dict(saved)
    if platform == "ebay":
        import ebay_alerts
        from ebay_store import configuration

        config = configuration()
        token, chat_id = config["telegram_token"], config["chat_id"]
        details = ebay_alerts.get_details(row)
    else:
        token, chat_id = db.get_parameter("telegram_token"), db.get_parameter(
            "telegram_chat_id"
        )
        details = vinted_alerts.get_details(row)
    if not details or not token or not chat_id:
        raise ValueError("The saved alert or Telegram connection is unavailable.")
    details = dict(
        details, name="PHOTO & BUTTON TEST · " + details.get("name", platform)
    )

    async def ready(*args, **kwargs):
        pass

    async with Bot(token) as bot:
        first = await send_initial(
            bot, chat_id, row, details, ready, require_photo=True
        )
        row["telegram_message_id"] = first.message_id
        if platform == "ebay" and not ebay_alerts.track_preview(row):
            raise ValueError("This listing was removed during the test.")
        await asyncio.sleep(1.1)
        await enrich(bot, chat_id, row, details, ready)
        query = SimpleNamespace(
            message=first,
            answer=ready,
            data="card:examples",
            from_user=SimpleNamespace(id=chat_id),
        )
        saved = load(platform, first.message_id)
        references = reference_page_ids(saved[0], saved[1]) if saved else []
        steps = [("card:examples", "examples")]
        if len(references) > 1:
            steps.extend(
                [("card:references:1", "examples:1"), ("card:references:0", "examples")]
            )
        steps.append(("card:listing", "listing"))
        for data, view in steps:
            await asyncio.sleep(1.1)
            query.data = data
            await handle_callback(bot, query, platform, chat_id)
            saved = load(platform, first.message_id)
            field = (
                "example_file_id" if view.startswith("examples") else "listing_file_id"
            )
            reference_id = (
                references[1 if view == "examples:1" else 0]
                if view.startswith("examples") and references
                else None
            )
            if (
                not saved
                or saved[2]["view"] != view
                or not saved[2][field]
                or (reference_id and not cached_example(bot, platform, reference_id))
            ):
                raise ValueError(
                    "The test photo was sent but Telegram did not confirm both picture buttons."
                )
    if len(references) > 1:
        return f"{platform.title()} PHOTO & BUTTON TEST sent. Telegram confirmed your first four references, additional references, switching back, and the listing photo in the same message. Hold the new notification on your iPhone to check its preview."
    return f"{platform.title()} PHOTO & BUTTON TEST sent. Telegram confirmed the initial listing photo, your saved examples, and switching back in the same message. Hold the new notification on your iPhone to check its preview."
