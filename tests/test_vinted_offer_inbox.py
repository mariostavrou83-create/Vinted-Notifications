"""Existing-chat discovery must stay read-only on Vinted and respect owner controls."""
import unittest
from contextlib import closing
from unittest.mock import Mock, call

import search_settings
import test_vinted_offers as fixture
import vinted_buyer
import vinted_offers as offers
from vinted_offer_inbox import HISTORY_GAP, RECENT_GAP, InboxScan


def chat(item="1001", recipient="222", cid="7001", **other):
    return {"id": cid, "conversation_type": "inquiry",
            "data": {"inventory_items": [{"id": item}]},
            "opposite_users": [{"data": {"id": recipient}}], **other}


class InboxScanTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.OfferTests("test_new_like_waits_full_five_minutes_across_worker_restart")
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.f.enable()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_offer_settings SET mode='inbox'")
        self.config = offers.state()
        self.now = self.f.now
        self.client = Mock(_verified_session=("111", b"offline", {}))
        self.scanner = InboxScan()

    def test_link_only_exact_match_no_send_or_detail_write(self):
        self.f.add()
        self.f.add(item=1002)
        self.client.request.return_value = {"conversations": [chat(), chat(item="1002", recipient="333", cid="7002")]}
        self.assertEqual(self.scanner.scan(self.client, self.config, self.now), 1)
        self.client.request.assert_called_once_with("GET", "/messaging/main/inbox")
        first, second = self.f.jobs()
        self.assertEqual(first["conversation_id"], "7001")
        self.assertIsNone(second["conversation_id"])
        self.assertEqual(first["status"], "queued")
        self.assertTrue(all(first[key] is None for key in ("transaction_id", "offer_id", "sent_at")))
        self.assertFalse(self.scanner.due(self.config, self.now + 5))
        self.assertTrue(self.scanner.due(self.config, self.now + RECENT_GAP))

    def test_skip_ambiguous_closed_negotiated_or_malformed(self):
        self.f.add()
        for rows in ([chat(), chat(cid="7002")], [chat(), chat(item="1002")],
                     [chat(allow_reply=False)], [chat(conversation_type="order")],
                     [chat(last_message={"data": {"entity_type": "offer_request_message"}})],
                     [chat(cid="../inquiries")], [chat(opposite_users=[None])], [chat(data=None)]):
            with self.subTest(rows=rows):
                self.client.request.return_value = {"conversations": rows}
                self.assertEqual(InboxScan().scan(self.client, self.config, self.now), 0)
        self.assertIsNone(self.f.jobs()[0]["conversation_id"])

    def test_prior_attempt_handoff_and_existing_binding_are_never_replaced(self):
        first, second, third = (self.f.add(item=item) for item in range(1001, 1004))
        with closing(search_settings.connection()) as conn, conn:
            offers.event(conn, "sending", job_id=first)
            offers.event(conn, "opened_on_vinted", job_id=second)
            conn.execute("UPDATE vinted_offer_jobs SET conversation_id='8000' WHERE id=?", (third,))
        self.client.request.return_value = {"conversations": [chat(item=str(i), cid=str(i+6000)) for i in range(1001, 1004)]}
        self.assertEqual(self.scanner.scan(self.client, self.config, self.now), 0)
        self.assertEqual([job["conversation_id"] for job in self.f.jobs()], [None, None, "8000"])

    def test_pause_during_read_prevents_linking_and_stops_scans(self):
        self.f.add()
        def interrupt(*args):
            offers.pause("")
            return {"conversations": [chat()]}
        self.client.request.side_effect = interrupt
        self.assertEqual(self.scanner.scan(self.client, self.config, self.now), 0)
        self.assertIsNone(self.f.jobs()[0]["conversation_id"])
        self.assertFalse(self.scanner.due(offers.state(), self.now + RECENT_GAP))
        self.scanner.scan(self.client, offers.state(), self.now + RECENT_GAP)
        self.assertEqual(self.client.request.call_count, 1)

    def test_mismatched_session_and_malformed_page_fail_closed(self):
        self.f.add()
        self.client._verified_session = ("999", b"offline", {})
        with self.assertRaises(vinted_buyer.BuyerError):
            self.scanner.scan(self.client, self.config, self.now)
        self.client.request.assert_not_called()
        self.client._verified_session = ("111", b"offline", {})
        self.client.request.return_value = {"conversations": None}
        with self.assertRaises(offers.OfferCheck):
            self.scanner.scan(self.client, self.config, self.now)
        self.assertIsNone(self.f.jobs()[0]["conversation_id"])

    def test_paced_backfill_does_not_repeat_cursor_or_starve_recent_inbox(self):
        self.f.add()
        self.client.request.return_value = {"conversations": [chat(item="2000")],
                                            "pagination": {"has_next": True, "next_cursor": "opaque"}}
        for elapsed in (0, 5, HISTORY_GAP, 2 * HISTORY_GAP, RECENT_GAP):
            self.scanner.scan(self.client, self.config, self.now + elapsed)
        self.assertEqual(self.client.request.call_args_list, [
            call("GET", "/messaging/main/inbox"),
            call("GET", "/messaging/main/inbox", params={"next_cursor": "opaque"}),
            call("GET", "/messaging/main/inbox"),
        ])
