"""Private worker errors and queue fairness. No network calls."""
import os
import unittest
from contextlib import closing
from unittest.mock import Mock, patch

import search_settings
import test_vinted_offers as fixture
import vinted_buyer as buyer
import vinted_offer_browser as bridge
import vinted_offers as offers


class StartupTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.OfferTests("test_new_like_waits_full_five_minutes_across_worker_restart")
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.f.enable(history="three_months")

    @patch.dict(os.environ, {"MSJ_BROWSER_TOKEN": "x" * 40})
    @patch("vinted_offer_browser.requests.Session")
    def test_private_contract_accepts_only_explicit_no_write_startup_error(self, factory):
        client = factory.return_value.__enter__.return_value
        client.get.return_value.status_code = 200
        client.get.return_value.json.return_value = {"ready": True}
        for code, payload, error in [
            (503, {"error": "browser_not_started"}, bridge.WorkerUnavailable),
            (503, {"error": "unknown"}, ValueError),
            (503, {"error": "browser_not_started", "sent": True}, ValueError),
            (422, {"error": "browser_not_started"}, ValueError),
            (403, {"error": "vinted_refused"}, bridge.VintedRefused),
        ]:
            with self.subTest(code=code, payload=payload):
                client.post.reset_mock()
                response = client.post.return_value
                response.status_code, response.content = code, b"offline"
                response.json.return_value = payload
                with self.assertRaises(error):
                    bridge.call("/inquiry", {})
                client.post.assert_called_once()

    def test_worker_not_ready_is_typed_only_before_submission(self):
        client = Mock(_verified_session=("111", b"offline", {}))
        client.exported.return_value = {"cookie_records": []}
        client.network = {"proxy": None}
        with patch("vinted_reconnect_browser._proxy_settings", return_value={}), patch(
            "vinted_offer_browser.call", side_effect=bridge.WorkerUnavailable
        ), self.assertRaises(buyer.BuyerError) as caught:
            bridge.create(client, {"account_id":"111", "item_id":"1001", "recipient_id":"222"})
        self.assertEqual((caught.exception.status, caught.exception.stage), (503, "browser_start"))

    def test_two_timeouts_wait_then_retry_once_even_after_restart(self):
        self.f.add()
        error = buyer.BuyerError("offline", 503, reason="network", stage="browser_start")
        with patch.object(bridge, "enabled", return_value=True), patch.object(
                bridge, "create", side_effect=error) as create:
            for elapsed, calls, due in [(0, 1, 60), (59, 1, 60), (60, 2, 180), (179, 2, 180)]:
                self.f.now = fixture.NOW + elapsed
                offers.OfferWorker(client_factory=self.f.factory, clock=lambda: self.f.now,
                                   item_reader=self.f.item_read).tick()
                config = offers.state()
                self.assertEqual((config["mode"], config["next_send"]), ("live", fixture.NOW + due))
                self.assertEqual(create.call_count, calls)
                self.assertFalse(self.f.client.writes())
                job, = self.f.jobs()
                self.assertEqual((job["status"], job["reason"]), ("queued", "browser_retry"))
        self.f.now = fixture.NOW + 180
        self.f.worker.tick()
        self.assertEqual(self.f.jobs()[0]["status"], "sent")
        self.assertEqual(len(self.f.client.writes()), 1)
        self.f.now += 180
        self.f.worker.tick()
        self.assertEqual(len(self.f.client.writes()), 1)

    def test_post_timeout_is_never_retried(self):
        self.f.add()
        def timeout():
            raise buyer.BuyerError("offline", 503, reason="network", stage="browser_start")
        self.f.client.before_offer = timeout
        self.f.worker.tick()
        self.assertEqual(self.f.jobs()[0]["status"], "uncertain")
        self.assertEqual(offers.state()["mode"], "paused")
        self.f.now += 1200
        self.f.worker.tick()
        self.assertEqual(len(self.f.client.writes()), 1)

    def test_held_chat_does_not_penalise_other_likers_of_same_item(self):
        first = self.f.add(item=1001, recipient=222, at=fixture.NOW - 1500)
        offers._finish(first, "skipped", "inquiry_review")
        oldest = self.f.add(item=1001, recipient=333, at=fixture.NOW - 900)
        self.f.add(item=1002, recipient=444, at=fixture.NOW - 600)
        self.assertEqual(self.f.worker.claim(offers.state())["id"], oldest)

    def test_future_notice_cannot_hide_real_favourites(self):
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_offer_settings SET scan_watermark=?,scan_latest=?",
                         (self.f.now + 86400, self.f.now + 86400))
        self.f.client.notifications = [fixture.notification(at=self.f.now + 600),
                                       fixture.notification(item=1002, at=self.f.now)]
        self.f.worker.scan(self.f.client, offers.state())
        self.assertEqual([job["item_id"] for job in self.f.jobs()], ["1002"])
        self.assertEqual(offers.state()["scan_watermark"], self.f.now)

    def test_browser_defer_preserves_owner_pause_and_longer_deadline(self):
        job = self.f.add()
        claimed = self.f.worker.claim(offers.state())
        offers.pause("")
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_offer_settings SET next_send=?", (self.f.now + 900,))
        offers.defer_browser_start(claimed, self.f.now)
        self.assertEqual(offers.state()["mode"], "paused")
        self.assertEqual(offers.state()["next_send"], self.f.now + 900)
        self.assertEqual(self.f.jobs()[0]["id"], job)
