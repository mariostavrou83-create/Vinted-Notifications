import json
import time
import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telegram.error import RetryAfter
from test_search_controls import DatabaseFixture

import finder_incidents as incidents
import search_settings
import vinted_home_controls


class FinderIncidentsTests(DatabaseFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.now = time.time()
        self.row = {"item_id": "1200", "title": "Ralph Lauren zip knit"}
        self.outcome = {
            "state": "failed_before_payment",
            "reason": "credentials",
            "message": "Vinted rejected the buying account sign-in.",
        }
        self.notice = SimpleNamespace(
            recipient_valid=lambda: True,
            chat_id="123",
            bot=SimpleNamespace(
                send_message=AsyncMock(return_value=SimpleNamespace(message_id=5))
            ),
        )

    def events(self):
        with closing(search_settings.connection()) as conn:
            return [
                json.loads(row[0])
                for row in conn.execute(
                    "SELECT value FROM parameters WHERE key GLOB ?",
                    (incidents.PREFIX + "*",),
                )
            ]

    def set_home(self, role, code, checked, page=None):
        with closing(search_settings.connection()) as conn, conn:
            incidents.write(
                conn,
                "home_monitor_status_" + role,
                {
                    "code": code,
                    "checked_at": checked,
                    "http_status": 401 if code == "credentials" else 200,
                },
            )
            if page:
                conn.execute(
                    "INSERT OR REPLACE INTO vinted_home_pages VALUES(?,?,?)",
                    (role, page, "[]"),
                )

    def add_delivery(self, item, found, status, attempts=0):
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                """INSERT INTO alert_outbox(item_id,search_name,content,url,title,price,currency,found_at,status,sent_at,attempts)
                         VALUES(?, 'Search', 'text', 'link', 'title','8','GBP',?,?,?,?)""",
                (item, found, status, found if status == "sent" else None, attempts),
            )

    async def test_failed_buy_push_is_separate_durable_and_deduplicated_per_tap(self):
        await incidents.queue_buy_failure(self.row, self.outcome, "first-tap")
        await incidents.queue_buy_failure(self.row, self.outcome, "first-tap")
        await incidents.queue_buy_failure(
            self.row, dict(self.outcome, state="paid"), "second-tap"
        )
        with patch.object(incidents.asyncio, "sleep", new=AsyncMock()):
            await incidents.deliver(self.notice)
            await incidents.deliver(self.notice)
        self.notice.bot.send_message.assert_awaited_once()
        self.assertIn(
            "stopped before payment",
            self.notice.bot.send_message.call_args.kwargs["text"],
        )
        self.assertEqual(self.events()[0]["target"], "reconnect")
        await incidents.queue_buy_failure(self.row, self.outcome, "real-second-tap")
        self.assertEqual(len(self.events()), 2)

    async def test_renewal_delay_links_to_status_and_keeps_saved_login(self):
        from vinted_buying import feedback_buttons

        with patch.dict("os.environ", {"DASHBOARD_URL": "https://finder.example"}):
            for reason in ("renewal_cooldown", "renewal_blocked", "renewal_failed"):
                outcome = dict(self.outcome, reason=reason)
                await incidents.queue_buy_failure(self.row, outcome, reason)
                urls = [button.url for row in feedback_buttons(self.row, outcome) for button in row]
                self.assertNotIn("https://finder.example/vinted/reconnect", urls)
            self.assertEqual([event["target"] for event in self.events()], ["buyer"] * 3)

    async def test_telegram_failure_retains_notice_until_retry_and_never_retries_purchase(
        self,
    ):
        await incidents.queue_buy_failure(self.row, self.outcome, "once")
        self.notice.bot.send_message.side_effect = RetryAfter(80)
        await incidents.deliver(self.notice)
        event = self.events()[0]
        self.assertNotIn("sent", event)
        self.assertGreaterEqual(event["due"], self.now + 80)
        self.assertIsNone(incidents.claim(self.now + 40))
        reserved = incidents.claim(self.now + 85)
        self.assertIsNotNone(reserved)
        self.assertIsNone(incidents.claim(self.now + 86))

    def test_home_rejection_is_reported_and_page_recovery_is_quiet(self):
        with patch("alert_controls.time.time", return_value=self.now - 30):
            vinted_home_controls.configure("1")
        self.set_home("seller", "credentials", self.now, page=self.now - 20)
        incidents.check_health(self.now)
        incidents.check_health(self.now + 1)
        self.set_home("seller", "busy", self.now + 2)
        incidents.check_health(self.now + 2)
        self.assertEqual(len(self.events()), 1)
        self.assertIn("HTTP 401", self.events()[0]["text"])
        self.set_home("seller", "checked", self.now + 3, page=self.now + 3)
        incidents.check_health(self.now + 3)
        self.assertEqual(len(self.events()), 1)
        self.set_home("seller", "credentials", self.now + 4)
        incidents.check_health(self.now + 4)
        self.assertEqual(len(self.events()), 2)
        self.assertTrue(all("HTTP 401" in e["text"] for e in self.events()))

    def test_listing_incident_needs_repeated_failures_and_a_real_listing_recovery(self):
        vinted_home_controls.configure("1")
        self.set_home("seller", "checked", self.now, page=self.now)
        last_ok = self.now - 10

        def observe(at, code, failed, retry, ok):
            with closing(search_settings.connection()) as conn, conn:
                incidents.write(conn, "home_monitor_status_seller", {
                    "code": code,
                    "checked_at": at,
                    "last_detail_failure": failed,
                    "detail_retry_at": retry,
                    "last_detail_ok": ok,
                })
            incidents.check_health(at)

        observe(self.now, "listing_deferred", self.now, self.now + 60, last_ok)
        self.assertEqual(self.events(), [])
        second = self.now + 61
        observe(second, "listing_deferred", second, second + 120, last_ok)
        observe(second + 1, "checked", second, second + 120, last_ok)
        events = self.events()
        self.assertEqual([e["kind"] for e in events], ["MSJ Home listing checks"])
        self.assertIn(incidents.uk(second), events[0]["text"])
        self.assertIn(incidents.uk(last_ok), events[0]["text"])

        resumed = second + 121
        observe(resumed, "checked", second, 0, resumed)
        observe(resumed + 1, "checked", second, 0, resumed)
        self.assertEqual(len(self.events()), 2)
        self.assertEqual(sum("recovered" in e["text"] for e in self.events()), 1)

    def test_buying_account_is_checked_without_reading_its_home(self):
        vinted_home_controls.configure("1")
        self.set_home("buyer", "credentials", self.now)
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_buyer SET user_id='99',session=X'01',enabled=1,verified_at=? WHERE id=1",
                (self.now - 40,),
            )
            conn.execute(
                "UPDATE vinted_buyer_access SET reason='credentials',stage='identity',http_status=401,checked=? WHERE id=1",
                (self.now,),
            )
        incidents.check_health(self.now)
        self.assertEqual([e["kind"] for e in self.events()], ["Autobuy account"])

    def test_quiet_period_and_failed_delivery_are_different_incidents(self):
        self.add_delivery("1", self.now - 1930, "sent")
        search_settings.record_health(1, self.now, 0.1, 1, "")
        incidents.check_health(self.now)
        self.assertTrue(any("still checking" in e["text"] for e in self.events()))
        self.assertFalse(any(e["kind"] == "Telegram delivery" for e in self.events()))
        self.add_delivery("2", self.now - 120, "pending", 1)
        incidents.check_health(self.now + 1)
        self.assertTrue(any(e["kind"] == "Telegram delivery" for e in self.events()))
        self.assertEqual(
            sum(e["kind"] == "30-minute listing update" for e in self.events()), 1
        )

    def test_poll_success_cannot_hide_stopped_extraction_or_clear_its_warning(self):
        def poll(at):
            search_settings.record_health(1, at - 1, 0.1, 1, "")
            incidents.check_health(at)

        def process(at):
            search_settings.remember_listing_frontier(1, [], at)

        process(self.now - 330)
        poll(self.now)
        self.assertFalse(self.events())
        poll(self.now + 45)
        poll(self.now + 90)
        events = self.events()
        self.assertEqual([e["kind"] for e in events], ["Saved-search processing"])
        self.assertIn(incidents.uk(self.now - 330), events[0]["text"])
        process(self.now + 120)
        poll(self.now + 135)
        poll(self.now + 180)
        self.assertEqual(len(self.events()), 2)
        self.assertTrue(any("processing · recovered" in e["text"] for e in self.events()))

    def test_search_stall_and_heartbeat_gap(self):
        incidents.check_health(self.now)
        search_settings.record_health(1, self.now + 1, 0.1, 1, "")
        incidents.check_health(self.now + 601)
        kinds = [e["kind"] for e in self.events()]
        self.assertIn("service", kinds)
        self.assertIn("Saved searches", kinds)
        search_settings.record_health(1, self.now + 602, 0.1, 1, "")
        incidents.check_health(self.now + 603)
        self.assertTrue(
            any("Saved searches · recovered" in e["text"] for e in self.events())
        )
