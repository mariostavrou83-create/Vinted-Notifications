"""Offline browser contract and SQLite offer-queue checks for a single slow chat."""
import time
import unittest
from contextlib import closing
from unittest.mock import Mock, patch

import requests
import search_settings
import test_vinted_offers as fixture
import vinted_buyer as buyer
import vinted_offer_browser as bridge
import vinted_offers as offers


class ChatTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.OfferTests("test_new_like_waits_full_five_minutes_across_worker_restart")
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.f.enable(history="three_months")

    def restart(self):
        self.f.worker = offers.OfferWorker(
            client_factory=self.f.factory, clock=lambda: self.f.now, item_reader=self.f.item_read
        )
        self.f.worker.tick()

    def browser_tick(self, status=408, body=None, headers=None):
        client = self.f.client
        client.exported = Mock(return_value={"cookie_records": []})
        client.network = {"proxy": None}
        ready = bridge.WorkerReadiness(time.monotonic())
        with patch.object(bridge, "enabled", return_value=True), patch.object(
            bridge, "prepare_worker", return_value=ready
        ), patch("vinted_reconnect_browser._proxy_settings", return_value={}), patch.object(
            bridge.requests, "Session"
        ) as factory, patch.dict(bridge.os.environ, {"MSJ_BROWSER_TOKEN": "x" * 40}):
            send = factory.return_value.__enter__.return_value.post
            response = send.return_value
            response.status_code = status
            response.content = b"offline"
            response.headers = headers or {}
            response.json.return_value = body if body is not None else {"error": "conversation_timeout"}
            self.f.worker.tick()
            send.assert_called_once()

    def test_timeout_skips_only_that_pair_then_same_item_other_buyer_can_receive(self):
        first = self.f.add()
        self.f.add(recipient=333)
        self.browser_tick()
        self.assertEqual(offers.state()["mode"], "live")
        self.assertEqual([j["status"] for j in self.f.jobs()], ["skipped", "queued"])
        self.assertEqual(self.f.jobs()[0]["reason"], "chat_timeout")
        self.assertIsNone(self.f.jobs()[0]["sent_at"])
        self.assertFalse(self.f.client.writes())
        self.f.client.notifications = [fixture.notification(at=fixture.NOW - offers.LIKE_DELAY)]
        self.f.now += 5
        self.restart()
        self.assertEqual(self.f.client.recipient_id, "333")
        self.assertEqual([j["status"] for j in self.f.jobs()], ["skipped", "sent"])
        self.f.now += 300
        self.restart()
        self.assertEqual(len(self.f.client.writes()), 1)
        with closing(search_settings.connection()) as conn:
            events = conn.execute(
                "SELECT action,reason FROM vinted_offer_events WHERE job_id=?", (first,)
            )
            self.assertEqual([tuple(row) for row in events], [("skipped", "chat_timeout")])

    def test_unknown_browser_response_still_holds(self):
        self.f.add()
        self.browser_tick(422, {"error": "browser_action_not_confirmed"})
        self.assertEqual(offers.state()["mode"], "paused")
        self.assertEqual(self.f.jobs()[0]["reason"], "shape")
        self.assertFalse(self.f.client.writes())

    def test_timeout_label_cannot_override_a_provider_wait(self):
        self.f.add()
        self.browser_tick(headers={"Retry-After": "180"})
        self.assertEqual(offers.state()["mode"], "paused")
        self.assertFalse(self.f.client.writes())

    def test_skip_requires_exact_response(self):
        self.f.add()
        self.browser_tick(body={"error": "conversation_timeout", "extra": "unrecognised"})
        self.assertEqual(offers.state()["mode"], "paused")
        self.assertFalse(self.f.client.writes())

    def test_unanswered_conversation_get_is_skipped_and_not_reopened(self):
        self.f.add()
        self.f.add(item=1002, recipient=333)

        def timeout(method, path, body):
            if path == "/messaging/main/conversations/7001":
                error = requests.Timeout()
                error.unanswered_get = True
                try:
                    raise error
                except requests.RequestException:
                    raise buyer.BuyerError("offline", reason="network") from None

        self.f.client.fail = timeout
        self.f.worker.tick()
        self.assertEqual(self.f.jobs()[0]["reason"], "chat_timeout")
        self.assertEqual(self.f.jobs()[0]["conversation_id"], "7001")
        self.assertFalse(self.f.client.writes())
        self.f.client.fail = None
        self.f.now += 5
        self.restart()
        self.assertEqual([j["status"] for j in self.f.jobs()], ["skipped", "sent"])
        self.assertEqual(len(self.f.client.writes()), 1)

    def test_offer_post_timeout_is_uncertain_and_never_replayed(self):
        self.f.add()
        self.f.add(recipient=333)

        def timeout():
            raise buyer.BuyerError("offline", reason="chat_timeout", stage="conversation")

        self.f.client.before_offer = timeout
        self.f.worker.tick()
        self.assertEqual(offers.state()["mode"], "paused")
        self.assertEqual(self.f.jobs()[0]["status"], "uncertain")
        self.f.now += 600
        self.restart()
        self.assertEqual(len(self.f.client.writes()), 1)

    def test_concurrent_owner_pause_and_later_deadline_survive_skip(self):
        self.f.add()
        job = self.f.worker.claim(offers.state())
        offers.pause("")
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_offer_settings SET next_send=?", (self.f.now + 900,))
        offers._skip_chat_timeout(job, self.f.now)
        self.assertEqual(offers.state()["mode"], "paused")
        self.assertEqual(offers.state()["next_send"], self.f.now + 900)
        self.assertEqual(self.f.jobs()[0]["status"], "skipped")

    def test_skip_cannot_overwrite_send_evidence(self):
        self.f.add()
        job = self.f.worker.claim(offers.state())
        with closing(search_settings.connection()) as conn, conn:
            offers.event(conn, "sending", job_id=job["id"], now=self.f.now)
        offers._skip_chat_timeout(job, self.f.now)
        self.assertEqual(self.f.jobs()[0]["status"], "checking")
