"""Current inquiry validation and never-attempted queue recovery, fully offline."""
import copy
import unittest
from contextlib import closing
from unittest.mock import patch, Mock

import search_settings
import test_vinted_offers as fixture
import vinted_buyer as buyer
import vinted_offers as offers
from test_vinted_network import response
from test_search_controls import DatabaseFixture
from vinted_offer_inquiries import checked_inquiry, conversation_id, recover_obsolete_inquiries_once, failure_evidence

CID = "01a1a36a-3a23-7d6b-902b-bc85860d0ebf"
JOB = {"recipient_id": "222", "item_id": "1001", "account_id": "111"}


def inquiry():
    return {"id": CID, "conversation_type": "inquiry", "allow_reply": True,
            "data": {"transaction_id": "8001", "current_user_side": "seller",
                     "items": [{"inventory_item_id": "1001", "is_deleted": False}]},
            "opposite_users": [{"data": {"id": "222"}}], "messages": []}


class InquiryTests(DatabaseFixture, unittest.TestCase):
    def test_inbox_gateway_allows_read_only(self):
        client = buyer.Client()
        self.addCleanup(client.session.close)
        with patch.object(client.session, "request", return_value=response(data={"conversations": []})) as request:
            client.request("GET", "/messaging/main/inbox")
            self.assertEqual(request.call_args.args[1], "https://api.vinted.co.uk/messaging/main/inbox")
            for method in ("POST", "PUT", "DELETE"):
                with self.assertRaises(buyer.BuyerError):
                    client.request(method, "/messaging/main/inbox")
            self.assertEqual(request.call_count, 1)
            client.request("GET", "/messaging/main/inbox", params={"next_cursor": "opaque-offline-cursor"})
            self.assertEqual(request.call_args.kwargs["params"], {"next_cursor": "opaque-offline-cursor"})
            for params in ({"next_cursor": "bad\nvalue"}, {"next_cursor": ""}, {"next_cursor": 123}, {"filter": "all"}):
                with self.assertRaises(buyer.BuyerError):
                    client.request("GET", "/messaging/main/inbox", params=params)
            self.assertEqual(request.call_count, 2)

    def test_inbox_pagination_is_bounded_and_repeated_cursor_stops(self):
        from vinted_offer_inbox import read_inbox
        client = Mock()
        client.request.return_value = {"conversations": [{"id": "offline"}], "pagination": {"has_next": True, "next_cursor": "same"}}
        with patch("vinted_offer_inbox.time.sleep"):
            result = read_inbox(client)
        self.assertEqual(len(result["conversations"]), 2)
        self.assertEqual(client.request.call_count, 2)
        self.assertTrue(all(call.args == ("GET", "/messaging/main/inbox") for call in client.request.call_args_list))

    def test_error_diagnostics_keep_only_protocol_words(self):
        self.assertEqual(failure_evidence({"code": "ReceiverBlocked", "message": "The receiver is blocked"}),
                         {"code": "receiver blocked", "message": "the receiver is blocked"})
        rendered = str(failure_evidence({"code": "PRIVATE_SECRETVALUE", "message": "mario@example.com secretcredential123", "access_token": "private-token"}))
        for secret in ("secretvalue", "mario", "example", "secretcredential", "123", "private-token"):
            self.assertNotIn(secret, rendered)

    def test_uuid_inquiry_binds_recipient_and_item(self):
        self.assertEqual(checked_inquiry(inquiry(), CID, JOB), (CID, "8001"))
        for value in (True, None, "../inquiries", "7001/replies", CID + "?x=1"):
            self.assertIsNone(conversation_id(value))

    def test_changed_relationship_or_missing_evidence_stops_send(self):
        changes = [lambda p: p.update(id="7001"),
                   lambda p: p["data"].update(current_user_side="buyer"),
                   lambda p: p["opposite_users"][0]["data"].update(id="333"),
                   lambda p: p["data"]["items"][0].update(inventory_item_id="1002"),
                   lambda p: p["data"]["items"].append(copy.deepcopy(p["data"]["items"][0])),
                   lambda p: p["data"].pop("transaction_id"),
                   lambda p: p.pop("messages"),
                   lambda p: p.update(messages=[{"data": {"entity_type": "unknown"}}])]
        for change in changes:
            payload = inquiry()
            change(payload)
            with self.assertRaises(offers.OfferCheck):
                checked_inquiry(payload, CID, JOB)

    def test_orders_deleted_items_and_blocked_chat_are_skipped(self):
        for change in (lambda p: p.update(conversation_type="order"),
                       lambda p: p.update(allow_reply=False),
                       lambda p: p["data"]["items"][0].update(is_deleted=True)):
            payload = inquiry()
            change(payload)
            with self.assertRaises(offers.OfferCheck) as caught:
                checked_inquiry(payload, CID, JOB)
            self.assertEqual(caught.exception.reason, "closed_conversation")

    def test_both_kinds_of_existing_negotiation_are_preserved(self):
        for kind in ("offer_message", "offer_request_message"):
            payload = inquiry()
            payload["messages"] = [{"message_type": "transaction", "data": {"entity_type": kind}}]
            with self.assertRaises(offers.OfferCheck) as caught:
                checked_inquiry(payload, CID, JOB)
            self.assertEqual(caught.exception.reason, "existing_offer")

    def test_gateway_scopes_consistency_token_to_one_matching_read(self):
        client = buyer.Client()
        self.addCleanup(client.session.close)
        client.csrf = "offline-legacy-www-token"
        client.headers()
        path = "/messaging/main/conversations/" + CID
        created = {"conversation_id": CID, "read_after_write_token": "offline-consistency-token"}
        with patch.object(client.session, "request", return_value=response(data=created)) as request:
            client.request("POST", "/messaging/main/inquiries", {"item_ids": ["1001"], "receiver_id": "222"})
            self.assertEqual(request.call_args.args[1], "https://api.vinted.co.uk/messaging/main/inquiries")
            self.assertEqual(request.call_args.kwargs["headers"]["X-CSRF-Token"], "75f6c9fa-dc8e-4e52-a000-e09dd4084b3e")
            self.assertEqual(client.session.headers["X-CSRF-Token"], "offline-legacy-www-token")
            client.request("GET", "/messaging/main/conversations/123")
            self.assertNotIn("Read-After-Write-Token", request.call_args.kwargs["headers"])
            client.request("GET", path)
            self.assertEqual(request.call_args.kwargs["headers"]["Read-After-Write-Token"], created["read_after_write_token"])
            client.request("GET", path)
            self.assertNotIn("Read-After-Write-Token", request.call_args.kwargs["headers"])
            for body in ({"item_ids": ["1", "2"], "receiver_id": "222"},
                         {"item_ids": ["1001"], "receiver_id": "../222"},
                         {"item_ids": ["1001"], "receiver_id": "222", "extra": True}):
                with self.assertRaises(buyer.BuyerError):
                    client.request("POST", "/messaging/main/inquiries", body)
            with self.assertRaises(buyer.BuyerError):
                client.request("GET", "/messaging/main/inquiries")


class InquiryRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.f = fixture.OfferTests("test_new_like_waits_full_five_minutes_across_worker_restart")
        self.f.setUp()
        self.addCleanup(self.f.tearDown)
        self.f.enable()

    def test_existing_inbox_recovery_only_caches_verified_eligible_chat(self):
        from vinted_offer_inbox import cache_existing
        self.f.add()
        job = self.f.jobs()[0]
        row = {"id": CID, "conversation_type": "inquiry", "data": {"inventory_items": [{"id": "1001"}]},
               "opposite_users": [{"data": {"id": "222"}}]}
        client = Mock(_verified_session=("111", b"offline", {}))
        client.request.return_value = inquiry()
        jobs = {("1001", "222"): job}
        self.assertEqual(cache_existing(client, [row], jobs), {"cached": 1})
        client.request.assert_called_once_with("GET", "/messaging/main/conversations/" + CID)
        saved = self.f.jobs()[0]
        self.assertEqual(saved["conversation_id"], CID)
        self.assertEqual(saved["transaction_id"], "8001")
        self.assertEqual(saved["status"], "queued")
        self.assertIsNone(saved["offer_id"])

    def test_existing_inbox_recovery_rejects_wrong_buyer_and_existing_offer(self):
        from vinted_offer_inbox import cache_existing
        self.f.add()
        job = self.f.jobs()[0]
        row = {"id": CID, "conversation_type": "inquiry", "data": {"inventory_items": [{"id": "1001"}]},
               "opposite_users": [{"data": {"id": "222"}}]}
        client = Mock(_verified_session=("111", b"offline", {}))
        payload = inquiry()
        payload["opposite_users"][0]["data"]["id"] = "333"
        client.request.return_value = payload
        self.assertEqual(cache_existing(client, [row], {("1001", "222"): job}), {"recipient": 1})
        payload = inquiry()
        payload["messages"] = [{"data": {"entity_type": "offer_message"}}]
        client.request.return_value = payload
        self.assertEqual(cache_existing(client, [row], {("1001", "222"): job}), {"existing_offer": 1})
        self.assertIsNone(self.f.jobs()[0]["conversation_id"])

    def skip(self, **fields):
        job = self.f.add(item=1001 + len(self.f.jobs()))
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_offer_jobs SET status='skipped',reason='closed_conversation' WHERE id=?", (job,))
            for key, value in fields.items():
                conn.execute("UPDATE vinted_offer_jobs SET " + key + "=? WHERE id=?", (value, job))
        return job

    def test_recovery_rechecks_only_unattempted_legacy_failure_once(self):
        good = self.skip()
        self.skip(conversation_id=CID)
        self.skip(transaction_id="8001")
        self.skip(offer_id="9001")
        self.skip(sent_at=self.f.now)
        self.skip(reason="cancelled")
        attempted = self.skip()
        with closing(search_settings.connection()) as conn, conn:
            offers.event(conn, "sending", job_id=attempted, now=self.f.now)
        before = offers.state()
        self.assertEqual(recover_obsolete_inquiries_once(self.f.now), 1)
        self.assertEqual([j["id"] for j in self.f.jobs() if j["status"] == "queued"], [good])
        self.assertEqual(recover_obsolete_inquiries_once(self.f.now), 0)
        self.assertEqual(offers.state(), before)

    def test_manual_pause_or_uncertain_send_blocks_recovery(self):
        self.skip()
        offers.pause("")
        self.assertEqual(recover_obsolete_inquiries_once(self.f.now), 0)
        self.f.enable()
        self.skip(status="uncertain")
        self.assertEqual(recover_obsolete_inquiries_once(self.f.now), 0)
