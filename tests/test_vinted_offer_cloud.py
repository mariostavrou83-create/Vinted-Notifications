"""Exercise the cloud offer worker through real SQLite and an offline seller client."""
import unittest
from contextlib import closing
from unittest.mock import patch

import search_settings
import test_vinted_offers as fixture
import vinted_offers as offers


INBOX = "/messaging/main/inbox"
DETAIL = "/messaging/main/conversations/7001"
OFFERS = "/api/v2/transactions/8001/offers"


class CloudClient(fixture.FakeClient):
    def __init__(self):
        super().__init__()
        self.price = "20.00"
        self.item_id, self.recipient_id = "1001", "222"
        self.pagination = {"has_next": False}
        self.inbox = [{
            "id": "7001", "conversation_type": "inquiry",
            "data": {"inventory_items": [{"id": 1001, "title": "Jacket", "photos": []}]},
            "opposite_users": [{"data": {"id": 222}}],
            "last_message": {"data": {"entity_type": "message"}},
        }]

    def request(self, method, path, body=None, *, params=None):
        if method == "GET" and path == INBOX:
            self.calls.append((method, path, body))
            return {"conversations": self.inbox, "pagination": {"has_next": False}}
        if path == "/messaging/main/inquiries":
            raise AssertionError("Unexpected new conversation")
        result = super().request(method, path, body, params=params)
        if path == DETAIL:
            result["pagination"] = self.pagination
        return result


class CloudOfferTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.OfferTests("test_new_like_waits_full_five_minutes_across_worker_restart")
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.client = self.f.factory.return_value = CloudClient()
        self.f.enable("inbox")
        browser = patch("vinted_offer_browser.create", side_effect=AssertionError("Unexpected browser"))
        browser.start()
        self.addCleanup(browser.stop)

    def test_favourite_waits_five_minutes_then_checks_full_chat_and_records_receipt(self):
        self.client.notifications = [fixture.notification()]
        self.f.worker.tick()
        job, = self.f.jobs()
        self.assertEqual((job["account_id"], job["item_id"], job["recipient_id"]), ("111", "1001", "222"))
        self.assertIsNone(job["transaction_id"])
        self.f.now += 299
        self.f.worker.tick()
        self.assertFalse(self.client.writes())
        self.f.now += 1
        self.f.worker.tick()
        calls = self.client.calls
        self.assertLess(calls.index(("GET", INBOX, None)), calls.index(("GET", DETAIL, None)))
        self.assertLess(calls.index(("GET", DETAIL, None)), calls.index(self.client.writes()[0]))
        self.assertEqual([c for c in calls if c[0] != "GET"], [
            ("POST", OFFERS, {"offer": {"price": "19.00", "currency": "GBP"}})
        ])
        job, = self.f.jobs()
        self.assertEqual((job["status"], job["conversation_id"], job["transaction_id"], job["offer_id"]),
                         ("sent", "7001", "8001", "9001"))
        self.assertEqual(job["sent_at"], self.f.now)
        self.assertEqual(offers.state()["next_send"], self.f.now + 180)

    def test_unmatched_pairs_stay_pending_and_do_not_block_later_match(self):
        self.f.add(item=1002)
        self.f.add(recipient=333)
        self.f.worker.tick()
        self.assertFalse(self.client.writes())
        self.assertNotIn(("GET", DETAIL, None), self.client.calls)
        self.f.add()
        self.f.now += 90
        self.f.worker.tick()
        self.assertEqual([j["status"] for j in self.f.jobs()], ["queued", "queued", "sent"])
        self.assertEqual(len(self.client.writes()), 1)

    def test_existing_global_send_reservation_is_honoured(self):
        self.f.add()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_offer_settings SET next_send=?", (self.f.now + 180,))
        self.f.now += 179
        self.f.worker.tick()
        self.assertFalse(self.client.writes())
        self.f.now += 1
        self.f.worker.tick()
        self.assertEqual(len(self.client.writes()), 1)

    def test_full_chat_reveals_prior_negotiation_behind_latest_text(self):
        self.f.add()
        self.client.messages = [{"entity_type": "offer_request_message"}, {"entity_type": "message"}]
        self.f.worker.tick()
        job, = self.f.jobs()
        self.assertEqual((job["status"], job["reason"]), ("skipped", "existing_offer"))
        self.assertFalse(self.client.writes())

    def test_incomplete_history_in_full_chat_skips_send(self):
        self.f.add()
        self.client.pagination = {"has_next": True}
        self.f.worker.tick()
        job, = self.f.jobs()
        self.assertEqual((job["status"], job["reason"]), ("skipped", "incomplete_history"))
        self.assertFalse(self.client.writes())

    def test_detail_buyer_mismatch_pauses_even_with_exact_inbox_match(self):
        self.f.add()
        self.client.recipient_id = "333"
        self.f.worker.tick()
        self.assertEqual(offers.state()["pause_reason"], "recipient")
        self.assertFalse(self.client.writes())

    def test_missing_receipt_never_replays_on_resume(self):
        self.f.add()
        self.client.offer_result = {"code": 0}
        self.f.worker.tick()
        self.assertEqual(offers.state()["pause_reason"], "uncertain")
        self.f.now += 400
        self.f.enable("inbox")
        self.f.worker.tick()
        job, = self.f.jobs()
        self.assertEqual(job["status"], "uncertain")
        self.assertIsNone(job["sent_at"])
        self.assertEqual(len(self.client.writes()), 1)

    def test_auth_reconnect_preserves_inbox_even_after_prior_live_mode(self):
        self.f.enable("live")
        self.f.enable("inbox")
        self.f.add(recipient=333)
        with patch.object(offers.time, "time", return_value=self.f.now):
            offers.pause("auth")
        self.f.now += 1
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer SET verified_at=?", (self.f.now,))
        self.f.worker.tick()
        self.assertEqual(offers.state()["mode"], "inbox")
        self.assertEqual(self.f.jobs()[0]["status"], "queued")
        self.assertFalse(self.client.writes())

    def test_live_resume_prefers_different_item_and_buyer_after_refusal(self):
        self.f.enable("live")
        failed = self.f.add(at=self.f.now - 420)
        self.f.add(item=1002)
        self.f.add(recipient=333)
        independent = self.f.add(item=1003, recipient=444, at=self.f.now - 360)
        offers._finish(failed, "queued", "shape")
        offers.pause("shape")
        self.f.enable("live")
        self.assertEqual(self.f.worker.claim(offers.state())["id"], independent)

    def test_old_chat_held_only_after_independent_receipt_then_visible_for_review(self):
        self.f.enable("live", history="all")
        failed = self.f.add(at=self.f.now - 450)
        offers._finish(failed, "queued", "shape")
        with patch.object(offers.time, "time", return_value=self.f.now):
            offers.pause("shape")
        self.f.enable("live", history="all")
        receipt = self.f.add(item=1002, recipient=333)
        offers._finish(receipt, "sent", offer_id="9001", sent_at=self.f.now + 1)
        next_id = self.f.add(item=1003, recipient=444)
        self.f.now += 181
        self.assertEqual(self.f.worker.claim(offers.state())["id"], next_id)
        job = self.f.jobs()[0]
        self.assertEqual((job["status"], job["reason"]), ("skipped", "inquiry_review"))
        self.assertIsNone(self.f.worker.claim(offers.state()))
        self.assertEqual(offers.snapshot()["jobs"][0]["id"], failed)
        self.assertTrue(offers.recheck(failed))
        self.assertEqual(self.f.worker.claim(offers.state())["id"], failed)

    def test_old_receipt_or_same_member_does_not_resolve_refusal(self):
        self.f.enable("live")
        failed = self.f.add(at=self.f.now - 450)
        offers._finish(failed, "queued", "restricted")
        with patch.object(offers.time, "time", return_value=self.f.now):
            offers.pause("restricted")
        self.f.enable("live")
        old = self.f.add(item=1002, recipient=333)
        offers._finish(old, "sent", offer_id="9001", sent_at=self.f.now - 30)
        other = self.f.add(item=1003, recipient=222)
        offers._finish(other, "sent", offer_id="9002", sent_at=self.f.now + 1)
        next_id = self.f.add(item=1004, recipient=444)
        self.f.now += 181
        self.assertEqual(self.f.worker.claim(offers.state())["id"], next_id)
        self.assertEqual(self.f.jobs()[0]["status"], "queued")
