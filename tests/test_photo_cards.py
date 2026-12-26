"""Working phone-photo transport, same-message controls and deletion races."""

import asyncio
import json
import os
import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from telegram.error import BadRequest, NetworkError
from test_dashboard import photo_bytes
from test_ebay_monitor import EbayFixture, item
from test_finds_delivery import outbox
from test_search_controls import DatabaseFixture

import alert_delivery
import alert_images
import dashboard_store
import db
import ebay_alerts
import ebay_privacy
import photo_cards
import search_settings
import vinted_alerts


def message(number=42, file_id="listing-photo"):
    return SimpleNamespace(message_id=number, photo=[SimpleNamespace(file_id=file_id)])


def bot():
    return SimpleNamespace(
        send_photo=AsyncMock(return_value=message()),
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=42, photo=[])),
        edit_message_media=AsyncMock(return_value=message(file_id="example-photo")),
        edit_message_caption=AsyncMock(),
        edit_message_text=AsyncMock(),
        do_api_request=AsyncMock(),
    )


def query(data="card:examples", chat_id=123):
    return SimpleNamespace(
        data=data,
        answer=AsyncMock(),
        from_user=SimpleNamespace(id=chat_id),
        message=SimpleNamespace(message_id=42, chat=SimpleNamespace(id=chat_id)),
    )


class PhotoCardTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        photo_cards.enable()
        dashboard_store.save_search(
            1,
            {
                "query_name": "Jeans",
                "query": search_settings.get_search(1)["query"],
                "revision": "0",
                "max_buy": "15",
                "reminder": "Check <label> & pockets",
            },
            photo_bytes(),
        )
        self.batch(1, [110])
        self.row = outbox(110)
        self.details = vinted_alerts.get_details(self.row)
        self.details["photos"] = [
            "https://images1.vinted.net/a.jpg",
            "https://images1.vinted.net/b.jpg",
        ]
        description = patch(
            "vinted_gallery.fetch_listing",
            return_value={
                "photos": [],
                "description": "Soft cotton with a small mark on one cuff.",
                "state": "ready",
            },
        )
        description.start()
        self.addCleanup(description.stop)
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_alert_details SET payload=? WHERE item_id='110'",
                (json.dumps(self.details),),
            )
        self.bot = bot()
        self.worker = alert_delivery.VintedDeliveryWorker(self.bot, "123")
        self.worker.send_slot_delay = lambda: 0
        download = patch.object(
            alert_images, "listing_collage", new=AsyncMock(return_value=photo_bytes())
        )
        self.download = download.start()
        self.addCleanup(download.stop)

    async def asyncTearDown(self):
        await self.worker.close()

    async def send(self):
        await self.worker.tick(now=1000)
        await self.worker.tick(now=1002)
        if self.worker.photo_task:
            await self.worker.photo_task

    def make_home_card(self):
        from test_home_feed_delivery import discovery

        self.details["home_discovery"] = discovery()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("INSERT OR REPLACE INTO parameters VALUES('home_monitor_enabled','1')")
            conn.execute("UPDATE alert_outbox SET content='🏠 Home find' WHERE item_id='110'")
            conn.execute("UPDATE vinted_alert_details SET payload=? WHERE item_id='110'",
                         (json.dumps(self.details),))
        self.row = outbox(110)

    @patch.dict(os.environ, MSJ_FAST_HOME_ALERTS="1")
    async def test_home_link_and_autobuy_arrive_before_media_then_same_message_gets_photo(self):
        self.make_home_card()
        with patch("vinted_alerts.time.time", return_value=1020):
            await self.worker.tick(now=1000)
            self.download.assert_not_awaited()
            self.bot.send_photo.assert_not_awaited()
            self.bot.send_message.assert_awaited_once()
            sent = self.bot.send_message.await_args.kwargs
            self.assertEqual(sent["reply_markup"].inline_keyboard[1][0].callback_data, "buy:click")
            self.assertTrue(photo_cards.load("vinted", 42)[1]["fast_home_alert"])
            self.assertEqual(outbox(110)["photo_status"], "pending")
            await self.worker.tick(now=1002)
            await self.worker.photo_task
        self.bot.edit_message_media.assert_awaited_once()
        self.assertEqual(self.bot.edit_message_media.await_args.kwargs["message_id"], 42)
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(outbox(110)["photo_status"], "sent")

    @patch.dict(os.environ, MSJ_FAST_HOME_ALERTS="1")
    async def test_fast_home_still_cancels_expired_alerts_before_sending(self):
        self.make_home_card()
        with patch("vinted_alerts.time.time", return_value=1061):
            await self.worker.tick(now=1000)
        self.bot.send_message.assert_not_awaited()
        self.bot.send_photo.assert_not_awaited()
        self.download.assert_not_awaited()
        self.assertEqual(outbox(110)["status"], "cancelled")

    @patch.dict(os.environ, MSJ_FAST_HOME_ALERTS="1")
    async def test_fast_home_still_cancels_paused_alerts_before_sending(self):
        import alert_controls

        self.make_home_card()
        alert_controls.set_paused("home", True)
        with patch("vinted_alerts.time.time", return_value=1020):
            await self.worker.tick(now=1000)
        self.bot.send_message.assert_not_awaited()
        self.bot.send_photo.assert_not_awaited()
        self.download.assert_not_awaited()
        self.assertEqual(outbox(110)["status"], "cancelled")

    @patch.dict(os.environ, MSJ_FAST_HOME_ALERTS="1")
    async def test_fast_home_restart_after_text_receipt_enriches_same_message_once(self):
        self.make_home_card()
        with patch("vinted_alerts.time.time", return_value=1020):
            # Lose the worker after its atomic card/receipt commit but before
            # finish releases the lease. Recovery must never send a new alert.
            with patch.object(alert_delivery, "finish", side_effect=RuntimeError("offline crash")):
                with self.assertRaises(RuntimeError):
                    await self.worker.tick(now=1000)
            self.assertEqual(outbox(110)["status"], "sent")
            self.assertEqual(outbox(110)["telegram_message_id"], 42)
            self.assertTrue(photo_cards.load("vinted", 42)[1]["fast_home_alert"])
            self.download.assert_not_awaited()
            await self.worker.close()
            self.worker = alert_delivery.VintedDeliveryWorker(self.bot, "123")
            self.worker.send_slot_delay = lambda: 0
            self.assertFalse(await self.worker.tick(now=1119))
            await self.worker.tick(now=1121)
            await self.worker.photo_task
        self.bot.send_message.assert_awaited_once()
        self.bot.send_photo.assert_not_awaited()
        self.bot.edit_message_media.assert_awaited_once()
        self.assertEqual(self.bot.edit_message_media.await_args.kwargs["message_id"], 42)
        self.assertEqual(outbox(110)["photo_status"], "sent")

    @patch.dict(os.environ, MSJ_FAST_HOME_ALERTS="1")
    async def test_home_without_durable_photo_job_or_original_transport_keeps_photo(self):
        self.make_home_card()
        row = dict(self.row, kind="listing")
        with patch.object(photo_cards, "send_initial", new_callable=AsyncMock) as send:
            for changed in (dict(kind="preview"), dict(photo_status="none")):
                await self.worker.send_listing(dict(row, **changed))
                self.assertNotIn("fast_home_alert", send.await_args.args[3])
            with patch("home_routing_delivery.native_transport", return_value=bot()):
                await self.worker.send_listing(row)
                self.assertNotIn("fast_home_alert", send.await_args.args[3])

    @patch.dict(os.environ, MSJ_FAST_SAVED_ALERTS="1")
    async def test_fast_search_delivers_link_and_buy_before_downloading_any_image(self):
        await self.worker.tick(now=1000)
        self.download.assert_not_awaited()
        self.bot.send_photo.assert_not_awaited()
        self.bot.send_message.assert_awaited_once()
        sent = self.bot.send_message.await_args.kwargs
        buttons = sent["reply_markup"].inline_keyboard
        self.assertEqual(buttons[0][0].url, self.row["url"])
        self.assertEqual(buttons[1][0].text, "Autobuy")
        self.assertIn(self.row["title"], sent["text"])
        self.assertTrue(sent["link_preview_options"].is_disabled)
        self.assertEqual(outbox(110)["status"], "sent")
        self.assertEqual(outbox(110)["photo_status"], "pending")
        await self.worker.tick(now=1002)
        await self.worker.photo_task
        self.bot.edit_message_media.assert_awaited_once()
        self.assertEqual(self.bot.edit_message_media.await_args.kwargs["message_id"], 42)
        self.bot.send_message.assert_awaited_once()
        self.bot.send_photo.assert_not_awaited()
        self.assertEqual(outbox(110)["photo_status"], "sent")
        saved = photo_cards.load("vinted", 42)
        self.assertEqual(saved[2]["listing_file_id"], "example-photo")
        self.assertTrue(saved[1]["fast_saved_alert"])

    @patch.dict(os.environ, MSJ_FAST_SAVED_ALERTS="1")
    async def test_connect_failure_uses_next_paced_slot_then_restores_full_timeout(self):
        first = NetworkError("timed out")
        first.__cause__ = httpx.ConnectTimeout("connect")
        self.bot.send_message.side_effect = [first, SimpleNamespace(message_id=42, photo=[])]
        await self.worker.tick(now=1000)
        self.assertEqual(outbox(110)["status"], "pending")
        self.assertEqual(outbox(110)["next_attempt"], 1000)
        self.assertEqual(self.bot.send_message.await_args.kwargs["connect_timeout"], 1.25)
        self.assertEqual(self.bot.send_message.await_args.kwargs["read_timeout"], 8)
        self.assertIsNotNone(self.worker.last_send_started)
        await self.worker.tick(now=1000.1)
        self.assertEqual(self.bot.send_message.await_args.kwargs["connect_timeout"], 3)
        self.assertEqual(outbox(110)["status"], "sent")
        self.assertEqual(outbox(110)["attempts"], 2)
        self.download.assert_not_awaited()

    @patch.dict(os.environ, MSJ_FAST_SAVED_ALERTS="1")
    async def test_repeated_setup_failure_keeps_backoff(self):
        failure = NetworkError("pool timeout")
        failure.__cause__ = httpx.PoolTimeout("pool")
        self.bot.send_message.side_effect = failure
        await self.worker.tick(now=1000)
        await self.worker.tick(now=1001)
        self.assertEqual(outbox(110)["next_attempt"], 1005)
        self.assertFalse(await self.worker.tick(now=1002))

    @patch.dict(os.environ, MSJ_FAST_SAVED_ALERTS="1")
    async def test_ambiguous_read_timeout_keeps_backoff(self):
        failure = NetworkError("timeout")
        failure.__cause__ = httpx.ReadTimeout("unknown receipt")
        self.bot.send_message.side_effect = failure
        await self.worker.tick(now=1000)
        self.assertEqual(outbox(110)["next_attempt"], 1002)
        self.assertFalse(await self.worker.tick(now=1001))
        self.bot.send_message.assert_awaited_once()

    @patch.dict(os.environ, MSJ_FAST_SAVED_ALERTS="1")
    async def test_deferred_guide_does_not_cache_comparison_as_listing(self):
        self.details["buying_advice"] = "Max £10 delivered"
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_alert_details SET payload=? WHERE item_id='110'",
                         (json.dumps(self.details),))
        with patch("vinted_native.comparison_image", return_value=b"comparison") as compare:
            await self.worker.tick(now=1000)
            compare.assert_not_called()
            self.download.assert_not_awaited()
            await self.worker.tick(now=1002)
            await self.worker.photo_task
            compare.assert_called_once()
        self.download.assert_awaited_once_with(self.details["photos"][:1])
        _, details, card = photo_cards.load("vinted", 42)
        self.assertEqual(card["view"], "comparison")
        self.assertIsNone(card["listing_file_id"])
        self.assertEqual(details["comparison_file_id"], "example-photo")
        self.assertTrue(details["reference_photo_present"])
        self.assertEqual(details["rendered_listing_photos"], self.details["photos"][:1])
        self.bot.send_message.assert_awaited_once()
        self.bot.send_photo.assert_not_awaited()

    @patch.dict(os.environ, MSJ_FAST_SAVED_ALERTS="1")
    async def test_fast_download_cannot_overwrite_live_example_view(self):
        await self.worker.tick(now=1000)
        async def change_view(photos):
            self.assertFalse(photo_cards.lock("vinted", 42).locked())
            photo_cards.after_edit("vinted", 42, view="examples", file_id="my-example")
            return photo_bytes()
        self.download.side_effect = change_view
        await self.worker.tick(now=1002)
        await self.worker.photo_task
        self.download.assert_awaited_once()
        self.bot.edit_message_media.assert_not_awaited()
        self.bot.edit_message_caption.assert_awaited_once()
        self.assertEqual(photo_cards.load("vinted", 42)[2]["view"], "examples")

    @patch.dict(os.environ, MSJ_FAST_SAVED_ALERTS="1")
    async def test_fast_alert_does_not_defer_home_preview_or_existing_receipt(self):
        row = dict(self.row, kind="listing")
        with patch.object(photo_cards, "send_initial", new_callable=AsyncMock) as send:
            for changed in (dict(content="🏠 Home"), dict(query_id=None),
                            dict(kind="preview"), dict(photo_status="none")):
                await self.worker.send_listing(dict(row, **changed))
                self.assertNotIn("fast_saved_alert", send.await_args.args[3])
            with patch("home_routing_delivery.native_transport", return_value=bot()):
                await self.worker.send_listing(row)
                self.assertNotIn("fast_saved_alert", send.await_args.args[3])

    async def test_guide_shows_reference_and_one_listing_photo_immediately(self):
        details = dict(self.details, buying_advice="Max £10 delivered")
        with patch("vinted_native.comparison_image", return_value=b"comparison") as compare:
            await photo_cards.send_initial(self.bot, "123", self.row, details, AsyncMock())
        self.download.assert_awaited_once_with(details["photos"][:1])
        compare.assert_called_once()
        sent = self.bot.send_photo.await_args.kwargs
        self.assertEqual(sent["photo"].input_file_content, b"comparison")
        saved = photo_cards.load("vinted", 42)
        self.assertEqual(saved[2]["view"], "comparison")
        self.assertEqual(saved[1]["photos"], details["photos"])
        self.assertEqual(saved[1]["rendered_listing_photos"], details["photos"][:1])

    async def test_actual_worker_sends_photo_notes_and_controls_once_without_conversion(
        self,
    ):
        self.assertTrue(self.details["photo_card"])
        await self.send()
        self.bot.send_photo.assert_awaited_once()
        self.bot.send_message.assert_not_awaited()
        self.bot.do_api_request.assert_not_awaited()
        self.bot.edit_message_media.assert_not_awaited()
        sent = self.bot.send_photo.call_args.kwargs
        self.assertNotIn("Check &lt;label&gt; &amp; pockets", sent["caption"])
        self.assertNotIn("Your buying guide", sent["caption"])
        total = self.details["budget"]["total"] / 100
        self.assertTrue(sent["caption"].endswith(
            f"Title: <b>{self.row['title']}</b>\nBrand: {self.details['brand']}\n"
            f"Total: <b>£{total:.2f}</b>"
        ))
        self.assertTrue(sent["show_caption_above_media"])
        self.assertEqual(sent["photo"].input_file_content, photo_bytes())
        self.assertEqual(
            [b.text for r in sent["reply_markup"].inline_keyboard for b in r],
            ["Open Vinted listing ↗", "Autobuy", "Listing photos", "Your examples"],
        )
        self.download.assert_awaited_once_with(self.details["photos"])
        self.assertEqual(outbox(110)["photo_status"], "sent")

    async def test_description_edits_original_photo_caption_and_survives_examples(self):
        await self.send()
        self.assertIn(
            "Soft cotton with a small mark",
            self.bot.edit_message_caption.call_args.kwargs["caption"],
        )
        self.assertEqual(
            self.bot.edit_message_caption.call_args.kwargs["message_id"], 42
        )
        await photo_cards.handle_callback(self.bot, query(), "vinted", "123")
        self.assertIn(
            "Soft cotton with a small mark",
            self.bot.edit_message_media.call_args.kwargs["media"].caption,
        )
        self.bot.send_photo.assert_awaited_once()
        self.bot.send_message.assert_not_awaited()

    async def test_shared_cooldown_deferrals_do_not_exhaust_description_fetches(self):
        with patch("vinted_gallery.time.time", return_value=1002), patch(
            "vinted_gallery.fetch_listing",
            return_value={
                "photos": [],
                "description": "",
                "state": "cooldown",
                "retry_after": 1202,
            },
        ):
            await self.send()
        for now in (1203, 1404):
            with patch("vinted_gallery.time.time", return_value=now), patch(
                "vinted_gallery.fetch_listing",
                return_value={
                    "photos": [],
                    "description": "",
                    "state": "cooldown",
                    "retry_after": now + 200,
                },
            ):
                await self.worker.tick(now=now)
                if self.worker.photo_task:
                    await self.worker.photo_task
            self.assertEqual(outbox(110)["photo_status"], "pending")
            self.assertEqual(photo_cards.load("vinted", 42)[1]["listing_attempts"], 0)
        with patch("vinted_gallery.time.time", return_value=1605):
            await self.worker.tick(now=1605)
            if self.worker.photo_task:
                await self.worker.photo_task
        self.assertEqual(outbox(110)["photo_status"], "sent")
        saved = photo_cards.load("vinted", 42)[1]
        self.assertEqual(saved["listing_attempts"], 1)
        self.assertIn("Soft cotton", saved["description"])
        self.bot.send_photo.assert_awaited_once()
        self.bot.send_message.assert_not_awaited()

    async def test_description_retry_is_scheduled_and_preserves_examples_and_one_alert(
        self,
    ):
        with patch("vinted_gallery.time.time", return_value=1002), patch(
            "vinted_gallery.fetch_listing",
            return_value={"photos": [], "description": "", "state": "access_limited"},
        ) as fetch:
            await self.send()
            fetch.assert_called_once()
        pending = outbox(110)
        self.assertEqual(pending["status"], "sent")
        self.assertEqual(pending["photo_status"], "pending")
        self.assertGreaterEqual(pending["photo_next_attempt"], 1302)
        await photo_cards.handle_callback(self.bot, query(), "vinted", "123")
        self.bot.edit_message_media.reset_mock()
        with patch("vinted_gallery.time.time", return_value=1303):
            await self.worker.tick(now=1303)
            if self.worker.photo_task:
                await self.worker.photo_task
        self.assertEqual(outbox(110)["photo_status"], "sent")
        saved = photo_cards.load("vinted", 42)
        self.assertEqual(saved[2]["view"], "examples")
        self.assertIn("Soft cotton", saved[1]["description"])
        self.bot.edit_message_media.assert_not_awaited()
        self.bot.send_photo.assert_awaited_once()
        self.bot.send_message.assert_not_awaited()

    async def test_many_cooldowns_do_not_exhaust_telegram_edit_retry(self):
        with patch("vinted_gallery.time.time", return_value=1002), patch(
            "vinted_gallery.fetch_listing",
            return_value={
                "photos": [],
                "description": "",
                "state": "cooldown",
                "retry_after": 1012,
            },
        ):
            await self.send()
        for now in (1013, 1024, 1035, 1046, 1057, 1068):
            with patch("vinted_gallery.time.time", return_value=now), patch(
                "vinted_gallery.fetch_listing",
                return_value={
                    "photos": [],
                    "description": "",
                    "state": "cooldown",
                    "retry_after": now + 10,
                },
            ):
                await self.worker.tick(now=now)
                if self.worker.photo_task:
                    await self.worker.photo_task
        self.bot.edit_message_caption.side_effect = [NetworkError("offline"), None]
        for now in (1079, 1082):
            with patch("vinted_gallery.time.time", return_value=now):
                await self.worker.tick(now=now)
                if self.worker.photo_task:
                    await self.worker.photo_task
            self.assertEqual(
                outbox(110)["photo_status"], "pending" if now == 1079 else "sent"
            )
        self.assertEqual(photo_cards.load("vinted", 42)[1]["telegram_edit_failures"], 0)
        self.bot.send_photo.assert_awaited_once()
        self.bot.send_message.assert_not_awaited()

    async def test_failed_image_downloads_have_a_separate_three_attempt_cap(self):
        self.download.return_value = None
        await self.send()
        for now in (1013, 1024):
            await self.worker.tick(now=now)
            if self.worker.photo_task:
                await self.worker.photo_task
        self.assertEqual(outbox(110)["photo_status"], "failed")
        self.assertEqual(photo_cards.load("vinted", 42)[1]["listing_image_failures"], 3)
        self.assertEqual(self.download.await_count, 4)  # Initial send plus three edits.
        self.bot.send_message.assert_awaited_once()
        self.bot.send_photo.assert_not_awaited()

    async def test_new_gallery_photos_replace_initial_collage_in_same_message(self):
        await photo_cards.send_initial(
            self.bot, "123", self.row, self.details, AsyncMock()
        )
        expanded = self.details["photos"] + [
            "https://images1.vinted.net/c.jpg",
            "https://images1.vinted.net/d.jpg",
        ]
        with patch(
            "vinted_gallery.fetch_listing",
            return_value={
                "photos": expanded,
                "description": "Full description",
                "state": "ready",
            },
        ):
            await photo_cards.enrich(
                self.bot,
                "123",
                dict(self.row, telegram_message_id=42),
                self.details,
                AsyncMock(),
            )
        self.bot.edit_message_media.assert_awaited_once()
        self.assertEqual(self.download.call_args.args[0], expanded)
        saved = photo_cards.load("vinted", 42)
        self.assertEqual(saved[1]["rendered_listing_photos"], expanded)
        self.assertEqual(self.bot.edit_message_media.call_args.kwargs["message_id"], 42)
        self.bot.send_photo.assert_awaited_once()

    async def test_gallery_loading_preserves_example_view_and_refreshes_listing_on_tap(
        self,
    ):
        await photo_cards.send_initial(
            self.bot, "123", self.row, self.details, AsyncMock()
        )
        await photo_cards.handle_callback(self.bot, query(), "vinted", "123")
        self.bot.edit_message_media.reset_mock()
        expanded = self.details["photos"] + ["https://images1.vinted.net/c.jpg"]
        with patch(
            "vinted_gallery.fetch_listing",
            return_value={
                "photos": expanded,
                "description": "Full description",
                "state": "ready",
            },
        ):
            await photo_cards.enrich(
                self.bot,
                "123",
                dict(self.row, telegram_message_id=42),
                self.details,
                AsyncMock(),
            )
        self.bot.edit_message_media.assert_not_awaited()
        self.assertEqual(photo_cards.load("vinted", 42)[2]["view"], "examples")
        await photo_cards.handle_callback(
            self.bot, query("card:listing"), "vinted", "123"
        )
        self.assertEqual(self.download.call_args.args[0], expanded)
        self.assertEqual(
            photo_cards.load("vinted", 42)[1]["rendered_listing_photos"], expanded
        )

    async def test_missing_photo_still_finishes_description_without_second_notification(
        self,
    ):
        self.download.return_value = None
        await photo_cards.send_initial(
            self.bot, "123", self.row, self.details, AsyncMock()
        )
        complete = await photo_cards.enrich(
            self.bot,
            "123",
            dict(self.row, telegram_message_id=42),
            self.details,
            AsyncMock(),
        )
        self.assertFalse(complete)
        self.assertIn(
            "Soft cotton", self.bot.edit_message_text.call_args.kwargs["text"]
        )
        self.assertNotIn(
            "Loading from", self.bot.edit_message_text.call_args.kwargs["text"]
        )
        self.bot.send_message.assert_awaited_once()
        self.bot.send_photo.assert_not_awaited()

    async def test_working_photo_preview_uses_live_description_enrichment(self):
        db.set_parameter("telegram_token", "123456:offline-token")
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE alert_outbox SET photo_url=? WHERE item_id='110'",
                (self.details["photos"][0],),
            )
        manager = AsyncMock()
        manager.__aenter__.return_value = self.bot
        with patch("telegram.Bot", return_value=manager), patch(
            "asyncio.sleep", new=AsyncMock()
        ):
            await vinted_alerts.preview_and_enable(1, phone_mode="working_photo")
        self.bot.send_photo.assert_awaited_once()
        self.assertIn(
            "Soft cotton", self.bot.edit_message_caption.call_args.kwargs["caption"]
        )
        self.bot.send_message.assert_not_awaited()

    async def test_expired_listing_file_is_reuploaded_once_without_resending_alert(
        self,
    ):
        await self.send()
        self.bot.edit_message_media.side_effect = [
            BadRequest("Wrong file identifier"),
            message(file_id="fresh-listing"),
        ]
        await photo_cards.dispatch_callback(
            self.bot, query("card:listing"), "vinted", "123"
        )
        self.assertEqual(self.bot.edit_message_media.await_count, 2)
        self.assertNotIsInstance(
            self.bot.edit_message_media.call_args.kwargs["media"].media, str
        )
        self.assertEqual(
            photo_cards.load("vinted", 42)[2]["listing_file_id"], "fresh-listing"
        )
        self.bot.send_photo.assert_awaited_once()

    async def test_failed_description_edit_retries_cached_text_without_losing_buy_status(
        self,
    ):
        await photo_cards.send_initial(
            self.bot, "123", self.row, self.details, AsyncMock()
        )
        row = dict(self.row, telegram_message_id=42)
        with closing(search_settings.connection()) as conn, conn:
            details = photo_cards.load("vinted", 42)[1]
            details["buy_feedback"] = {
                "state": "unknown",
                "message": "Payment unconfirmed. Check Vinted before retrying.",
            }
            conn.execute(
                "UPDATE telegram_photo_cards SET details=?", (json.dumps(details),)
            )
        self.bot.edit_message_caption.side_effect = [NetworkError("offline"), None]
        with self.assertRaises(NetworkError):
            await photo_cards.enrich(self.bot, "123", row, self.details, AsyncMock())
        self.assertTrue(
            await photo_cards.enrich(self.bot, "123", row, self.details, AsyncMock())
        )
        self.assertEqual(self.bot.edit_message_caption.await_count, 2)
        text = self.bot.edit_message_caption.call_args.kwargs["caption"]
        self.assertIn("Soft cotton", text)
        self.assertIn("Payment unconfirmed", text)
        self.bot.send_photo.assert_awaited_once()
        self.bot.send_message.assert_not_awaited()

    async def test_examples_then_listing_change_only_same_message_and_reuse_files(self):
        await self.send()
        await photo_cards.handle_callback(self.bot, query(), "vinted", "123")
        first = self.bot.edit_message_media.call_args.kwargs
        self.assertEqual(first["message_id"], 42)
        self.assertNotIn("Check &lt;label&gt;", first["media"].caption)
        self.assertNotIn("Buying guide", str(first["reply_markup"]))
        await photo_cards.handle_callback(
            self.bot, query("card:listing"), "vinted", "123"
        )
        self.assertEqual(
            self.bot.edit_message_media.call_args.kwargs["media"].media, "listing-photo"
        )
        await photo_cards.handle_callback(self.bot, query(), "vinted", "123")
        self.assertEqual(
            self.bot.edit_message_media.call_args.kwargs["media"].media, "example-photo"
        )
        self.bot.send_photo.assert_awaited_once()
        self.bot.send_message.assert_not_awaited()
        self.download.assert_awaited_once()

    async def test_wrong_chat_cannot_read_example_or_change_message(self):
        await self.send()
        q = query(chat_id=999)
        await photo_cards.handle_callback(self.bot, q, "vinted", "123")
        self.bot.edit_message_media.assert_not_awaited()
        self.assertTrue(q.answer.call_args.kwargs["show_alert"])

    async def test_expired_callback_acknowledgement_does_not_prevent_photo_edit(self):
        await self.send()
        q = query()
        q.answer.side_effect = BadRequest("Query is too old")
        await photo_cards.dispatch_callback(self.bot, q, "vinted", "123")
        self.bot.edit_message_media.assert_awaited_once()

    async def test_example_file_cache_is_reused_between_alerts_but_never_bots(self):
        await self.send()
        await photo_cards.handle_callback(self.bot, query(), "vinted", "123")
        self.assertEqual(
            photo_cards.cached_example(self.bot, "vinted", self.row["reference_id"]),
            "example-photo",
        )
        other = SimpleNamespace(token="different-bot")
        self.assertIsNone(
            photo_cards.cached_example(other, "vinted", self.row["reference_id"])
        )
        self.assertIsNone(
            photo_cards.cached_example(self.bot, "ebay", self.row["reference_id"])
        )
        photo_cards.record(self.row, self.details, message(number=43))
        q = query()
        q.message.message_id = 43
        with patch.object(
            dashboard_store,
            "get_media",
            side_effect=AssertionError("cached examples must not reupload"),
        ):
            await photo_cards.handle_callback(self.bot, q, "vinted", "123")
        self.assertEqual(
            self.bot.edit_message_media.call_args.kwargs["media"].media, "example-photo"
        )

    async def test_lost_message_bookkeeping_recovers_existing_saved_alert(self):
        await self.send()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("DELETE FROM telegram_photo_cards")
        q = query()
        q.message.photo = [SimpleNamespace(file_id="listing-photo")]
        await photo_cards.dispatch_callback(self.bot, q, "vinted", "123")
        self.bot.edit_message_media.assert_awaited_once()
        self.assertIsNotNone(photo_cards.load("vinted", 42))

    async def test_invalid_cached_file_id_recovers_from_saved_image(self):
        await self.send()
        photo_cards.cache_example(
            self.bot, "vinted", self.row["reference_id"], "expired-file"
        )
        self.bot.edit_message_media.side_effect = [
            BadRequest("Wrong file identifier"),
            message(file_id="fresh-file"),
        ]
        await photo_cards.dispatch_callback(self.bot, query(), "vinted", "123")
        self.assertEqual(self.bot.edit_message_media.await_count, 2)
        self.assertEqual(
            photo_cards.cached_example(self.bot, "vinted", self.row["reference_id"]),
            "fresh-file",
        )

    async def test_one_corrupt_image_does_not_kill_callback_listener(self):
        await self.send()
        self.bot.edit_message_media.side_effect = ValueError("bad image")
        q = query()
        await photo_cards.dispatch_callback(self.bot, q, "vinted", "123")
        self.assertIn("tap the button again", q.answer.call_args.args[0])
        self.bot.edit_message_media.side_effect = None
        await photo_cards.dispatch_callback(self.bot, query(), "vinted", "123")
        self.assertEqual(photo_cards.load("vinted", 42)[2]["view"], "examples")

    async def test_long_emoji_notes_fit_caption_and_all_pages_preserve_every_character(
        self,
    ):
        details = dict(
            self.details,
            name="🧥" * 100,
            brand="👖" * 120,
            reminder="🧵&lt;label&gt; " * 160,
            guide="Buy up to <b>£15</b>",
            description="Long seller description 🧵 " * 120,
        )
        row = dict(self.row, title="😀" * 500)
        text, note_pages = photo_cards.captions(row, details)
        self.assertLessEqual(photo_cards.units(photo_cards.plain(text)), 1024)
        expected = "\n\n".join(
            photo_cards.plain(p) for p in vinted_alerts.sections(row, details)[3:] if p
        )
        self.assertEqual("".join(note_pages), expected)
        await photo_cards.send_initial(self.bot, "123", row, details, AsyncMock())
        for index in range(len(note_pages)):
            await photo_cards.handle_callback(
                self.bot, query(f"card:notes:{index}"), "vinted", "123"
            )
            args = self.bot.edit_message_caption.call_args.kwargs
            self.assertEqual(args["message_id"], 42)
            self.assertLessEqual(
                photo_cards.units(photo_cards.plain(args["caption"])), 1024
            )
            self.assertIn(note_pages[index], photo_cards.plain(args["caption"]))
        self.bot.send_photo.assert_awaited_once()

    def test_long_home_caption_keeps_recap_before_autobuy_status(self):
        row = dict(self.row, title="😀" * 500)
        details = dict(
            self.details,
            name="🧥" * 100,
            brand="👖" * 120,
            buying_advice="🧵" * 720,
            home_discovery={"source_role": "seller", "reason": "scraper_photo"},
            buy_feedback={"state": "in_progress", "message": "📦" * 180},
        )
        text, notes = photo_cards.captions(row, details)
        self.assertLessEqual(photo_cards.units(photo_cards.plain(text)), 1024)
        self.assertLess(text.index("Total: "), text.index("Autobuy progress"))
        self.assertNotIn("🧵" * 720, "".join(notes))

    async def test_missing_photo_fallback_and_retry_edit_never_send_second_notification(
        self,
    ):
        self.download.return_value = None
        await self.worker.tick(now=1000)
        self.bot.send_message.assert_awaited_once()
        self.download.return_value = photo_bytes()
        self.bot.edit_message_media.side_effect = NetworkError("offline")
        await self.worker.tick(now=1002)
        await self.worker.photo_task
        self.assertEqual(outbox(110)["photo_status"], "pending")
        self.bot.edit_message_media.side_effect = None
        await self.worker.tick(now=1020)
        await self.worker.photo_task
        self.assertEqual(outbox(110)["photo_status"], "sent")
        self.bot.send_message.assert_awaited_once()
        self.bot.send_photo.assert_not_awaited()
        self.assertEqual(self.bot.edit_message_media.call_args.kwargs["message_id"], 42)


class EbayPhotoCardTests(EbayFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        photo_cards.enable()
        self.search = self.enable(reminder="Check pockets")
        self.snapshot(self.search, [], 1000)
        self.snapshot(self.search, [item(123, seller={"username": "seller-one"})], 1020)
        self.row = self.outbox()[0]
        self.details = ebay_alerts.get_details(self.row)
        self.bot = bot()
        download = patch.object(
            alert_images, "listing_collage", new=AsyncMock(return_value=photo_bytes())
        )
        download.start()
        self.addCleanup(download.stop)

    def delete_seller(self):
        with closing(search_settings.connection()) as conn, conn:
            digest = conn.execute(
                "SELECT seller_hash FROM ebay_item_owners WHERE item_id=?",
                (self.row["item_id"],),
            ).fetchone()[0]
            ebay_privacy.purge(conn, {digest}, redact=True)

    async def test_actual_ebay_worker_uses_photo_in_first_delivery(self):
        worker = alert_delivery.EbayPhotoDeliveryWorker(self.bot, "123", "456")
        worker.send_slot_delay = lambda: 0
        try:
            await worker.tick(now=1100)
            await worker.tick(now=1102)
            await worker.photo_task
        finally:
            await worker.close()
        self.bot.send_photo.assert_awaited_once()
        self.bot.send_message.assert_not_awaited()
        self.assertIn(
            "Open eBay listing", self.bot.send_photo.call_args.kwargs["caption"]
        )
        self.assertEqual(
            photo_cards.load("ebay", 42)[0]["item_id"], self.row["item_id"]
        )

    async def test_ebay_working_preview_loads_description_and_tracks_same_photo(self):
        import ebay_store

        manager = AsyncMock()
        manager.__aenter__.return_value = self.bot
        config = dict(
            ebay_store.configuration(),
            telegram_token="123456:offline-token",
            chat_id="123",
        )
        with patch("telegram.Bot", return_value=manager), patch(
            "ebay_store.configuration", return_value=config
        ), patch(
            "ebay_images.fetch_details",
            return_value={
                "description": "Complete eBay description",
                "photos": self.details["photos"],
            },
        ), patch(
            "asyncio.sleep", new=AsyncMock()
        ):
            await ebay_alerts.preview(1, phone_mode="working_photo")
        self.bot.send_photo.assert_awaited_once()
        self.assertIn(
            "Complete eBay description",
            self.bot.edit_message_caption.call_args.kwargs["caption"],
        )
        self.bot.send_message.assert_not_awaited()
        with closing(search_settings.connection()) as conn:
            self.assertEqual(
                conn.execute("SELECT message_id FROM ebay_preview_messages").fetchone()[
                    0
                ],
                42,
            )

    async def test_deletion_cascades_cached_photos_and_disables_controls(self):
        await photo_cards.send_initial(
            self.bot, "123", self.row, self.details, AsyncMock()
        )
        self.delete_seller()
        self.assertIsNone(photo_cards.load("ebay", 42))
        with closing(search_settings.connection()) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT message_id FROM ebay_privacy_redactions"
                ).fetchone()[0],
                42,
            )
        await photo_cards.handle_callback(
            self.bot, query("card:listing"), "ebay", "123"
        )
        self.bot.edit_message_media.assert_not_awaited()

    async def test_deletion_during_initial_send_tracks_message_for_redaction(self):
        async def racing_send(**kwargs):
            self.delete_seller()
            return message()

        self.bot.send_photo.side_effect = racing_send
        await photo_cards.send_initial(
            self.bot, "123", self.row, self.details, AsyncMock()
        )
        self.assertIsNone(photo_cards.load("ebay", 42))
        with closing(search_settings.connection()) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT message_id FROM ebay_privacy_redactions"
                ).fetchone()[0],
                42,
            )

    async def test_deletion_during_callback_requeues_redaction_after_its_edit(self):
        await photo_cards.send_initial(
            self.bot, "123", self.row, self.details, AsyncMock()
        )

        async def racing_edit(**kwargs):
            self.delete_seller()
            with closing(search_settings.connection()) as conn, conn:
                conn.execute("DELETE FROM ebay_privacy_redactions")
            return message()

        self.bot.edit_message_media.side_effect = racing_edit
        await photo_cards.handle_callback(
            self.bot, query("card:listing"), "ebay", "123"
        )
        with closing(search_settings.connection()) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT message_id FROM ebay_privacy_redactions"
                ).fetchone()[0],
                42,
            )

    async def test_telegram_callback_listener_passes_owner_chat_and_advances_offset(
        self,
    ):
        update = SimpleNamespace(update_id=9, callback_query=query("card:listing"))
        self.bot.get_updates = AsyncMock(
            side_effect=[[update], asyncio.CancelledError()]
        )
        with patch.object(photo_cards, "handle_callback", new=AsyncMock()) as handler:
            with self.assertRaises(asyncio.CancelledError):
                await photo_cards.poll_ebay_callbacks(self.bot, "123")
            handler.assert_awaited_once_with(
                self.bot, update.callback_query, "ebay", "123"
            )
        self.assertEqual(self.bot.get_updates.call_args.kwargs["offset"], 10)
