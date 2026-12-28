"""Offline account-switch checks using isolated SQLite and a simulated Vinted client."""

import json
import os
import time
import unittest
from contextlib import closing
from unittest.mock import patch

import test_vinted_telegram_review as review_fixture
from test_vinted_buying import DEVICE

import search_settings
import vinted_accounts as accounts
import vinted_autobuy as autobuy
import vinted_buyer as buyer
import vinted_buying as buying
import vinted_payment_watch as watch
import vinted_telegram_review as review


class SelectedBuyerTests(unittest.TestCase):
    def setUp(self):
        self.fixture = review_fixture.ReviewTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.addCleanup(self.fixture.doCleanups)
        self.row = self.fixture.row
        self.roles = []

        def connected(**kwargs):
            role = accounts.current_role()
            self.roles.append(role)
            client = self.fixture.client
            client.account_role = role
            with closing(search_settings.connection()) as conn:
                identity, session = conn.execute(
                    f"SELECT user_id,session FROM {accounts.account_table('vinted_buyer')} WHERE id=1"
                ).fetchone()
            client._verified_session = (identity, session, {})
            autobuy.bind_client(client, identity)
            return client

        response = self.fixture.client.request.side_effect

        def checked_request(method, path, body=None):
            if (accounts.current_role() == "seller" and method != "GET"
                    and path.startswith("/api/v2/purchases/")):
                self.assertTrue(autobuy.can_submit(self.fixture.client, method, path))
            return response(method, path, body)

        self.fixture.client.request.side_effect = checked_request
        self.fixture.connected.side_effect = connected
        self.fixture.stack.enter_context(patch.dict(os.environ, {
            "MSJ_AUTOBUY_SELLER_USERNAME": "owner",
            "MSJ_TELEGRAM_REVIEW_ONLY": "0",
        }))
        with closing(search_settings.connection()) as conn, conn:
            accounts.preserve_seller(conn)
            conn.execute(
                "UPDATE vinted_buyer SET user_id='88',username='other',enabled=1,"
                "session=?,browser_info=? WHERE id=1",
                (buyer.encrypt({"cookies": {}}), json.dumps(dict(DEVICE, screen_width=999))),
            )
        autobuy.configure()

    def test_direct_purchase_uses_selected_account_and_device_once(self):
        self.assertEqual(buying.ready(self.row)[0]["user_id"], "99")
        self.assertEqual(buying.saved_browser_info(), DEVICE)
        self.assertEqual(buying.buy(self.row)["state"], "paid")
        self.assertEqual(buying.buy(self.row)["state"], "paid")
        self.assertEqual(buying.result("123")["buyer_id"], "99")
        self.assertEqual(self.roles, ["seller"])
        self.assertEqual(accounts.current_role(), "buyer")
        self.assertEqual(buyer.settings()["user_id"], "88")
        payments = self.fixture.posts("/payment")
        self.assertEqual(len(payments), 1)
        self.assertEqual(payments[0].args[2]["payment_options"]["browser_info"], DEVICE)

    def test_native_inquiry_uses_only_pinned_owner_and_rechecks_the_buyer_side(self):
        with patch.dict(os.environ, {"MSJ_OFFERS_NATIVE_INQUIRIES": "1"}), patch(
            "vinted_offer_browser.create", return_value={"conversation_id": "7001"}
        ) as create:
            self.assertEqual(buying.buy(self.row)["state"], "paid")
            self.assertEqual(buying.buy(self.row)["state"], "paid")
        create.assert_called_once_with(
            self.fixture.client,
            {
                "id": "autobuy",
                "account_id": "99",
                "item_id": "123",
                "recipient_id": "100",
            },
        )
        self.assertEqual(self.fixture.posts("/inquiries"), [])
        self.assertEqual(
            self.fixture.client.request.call_args_list[0].args,
            ("GET", "/messaging/main/conversations/7001"),
        )
        self.assertEqual(len(self.fixture.posts("/payment")), 1)
        self.assertEqual(self.roles, ["seller"])

    def test_native_inquiry_refusal_never_switches_account_or_resends(self):
        with patch.dict(os.environ, {"MSJ_OFFERS_NATIVE_INQUIRIES": "1"}), patch(
            "vinted_offer_browser.create",
            side_effect=buyer.BuyerError("Declined", status=403, reason="forbidden"),
        ) as create:
            outcome = buying.buy(self.row)
        self.assertEqual(outcome["state"], "failed_before_payment")
        self.assertEqual(outcome["reason"], "forbidden")
        create.assert_called_once()
        self.assertEqual(self.roles, ["seller"])
        self.fixture.client.request.assert_not_called()

    def test_session_change_during_native_inquiry_stops_before_build(self):
        def changed(client, job):
            with closing(search_settings.connection()) as conn, conn:
                conn.execute(
                    "UPDATE vinted_seller SET session=?",
                    (buyer.encrypt({"changed": True}),),
                )
            return {"conversation_id": "7001"}

        with patch.dict(os.environ, {"MSJ_OFFERS_NATIVE_INQUIRIES": "1"}), patch(
            "vinted_offer_browser.create",
            side_effect=changed,
        ):
            outcome = buying.buy(self.row)
        self.assertEqual(outcome["state"], "failed_before_payment")
        self.assertEqual(outcome["reason"], "account_changed")
        self.fixture.client.request.assert_not_called()

    def test_review_uses_selected_buyer_and_leaves_other_account_untouched(self):
        with patch.dict(os.environ, {"MSJ_TELEGRAM_REVIEW_ONLY": "1"}):
            self.fixture.quoted()
            self.assertFalse(autobuy.settings()["enabled"])
            self.assertTrue(buyer.settings()["enabled"])
            self.assertEqual(review.load_review()["buyer_id"], "99")
            review.approve("123", 1884)
            self.assertEqual(buying.buy(self.row)["state"], "paid")
            self.assertEqual(set(self.roles), {"seller"})
            self.assertEqual(len(self.fixture.posts("/payment")), 1)

    def test_other_buyer_approval_cannot_be_reused_after_switch(self):
        with patch.dict(os.environ, {"MSJ_TELEGRAM_REVIEW_ONLY": "1"}):
            with patch.dict(os.environ, {"MSJ_AUTOBUY_SELLER_USERNAME": ""}):
                self.fixture.approved()
                token = review.load_review()["token"]
            self.fixture.client.reset_mock()
            self.fixture.network.reset_mock()
            self.assertIsNone(review.public_review())
            self.assertEqual(review.reconcile_selected()["stage"], "buyer_account_changed")
            self.assertTrue(autobuy.settings()["enabled"])
            with self.assertRaises(buyer.BuyerError):
                review.approve("123", 1884)
            with self.assertRaises(buyer.BuyerError):
                buying.buy(self.row)
            self.fixture.network.assert_not_called()
        with self.assertRaises(buyer.BuyerError):
            buying.buy_checkout_quote(token)
        self.fixture.client.request.assert_not_called()
        self.assertIsNone(buying.result("123"))

    def test_review_replaced_during_checkout_stops_before_payment(self):
        def replace(stage):
            if stage == "selecting_delivery":
                saved = review.load_review()
                review.save_review(dict(saved, buyer_id="88"))

        with patch.dict(os.environ, {"MSJ_TELEGRAM_REVIEW_ONLY": "1"}):
            self.fixture.approved()
            result = buying.buy(self.row, progress=replace)
        self.assertEqual(result["state"], "failed_before_payment")
        self.assertEqual(self.fixture.posts("/payment"), [])

    def test_former_buyer_uncertainty_blocks_a_different_purchase(self):
        buying.claim({"item_id": "999"})
        buying.record("999", "unknown", "Check order", buyer_id="88")
        with self.assertRaises(buyer.BuyerError) as error:
            buying.buy(self.row)
        self.assertEqual(error.exception.reason, "earlier_payment_uncertain")
        self.assertEqual(self.roles, [])
        self.assertIsNone(buying.result("123"))

    def test_disabled_or_renamed_seller_never_falls_back_to_enabled_buyer(self):
        for update in ("enabled=0", "enabled=1,username='changed'"):
            with self.subTest(update=update):
                with closing(search_settings.connection()) as conn, conn:
                    conn.execute(f"UPDATE vinted_seller SET {update} WHERE id=1")
                with self.assertRaises(buyer.BuyerError):
                    buying.buy(self.row)
                self.assertTrue(buyer.settings()["enabled"])
        self.assertEqual(self.roles, [])

    def test_identity_change_at_durable_marker_stops_before_payment(self):
        original = buying.record

        def switched(item, state, message, **kwargs):
            if state == "paying":
                with closing(search_settings.connection()) as conn, conn:
                    conn.execute("UPDATE vinted_seller SET user_id='77' WHERE id=1")
            return original(item, state, message, **kwargs)

        with patch.object(buying, "record", side_effect=switched):
            self.assertEqual(buying.buy(self.row)["state"], "failed_before_payment")
        self.assertEqual(self.fixture.posts("/payment"), [])

    def test_preference_change_during_checkout_stops_before_payment(self):
        def change(stage):
            if stage == "loading_choices":
                with closing(search_settings.connection()) as conn, conn:
                    conn.execute("UPDATE vinted_seller SET preferred_card_last4='1234'")

        self.assertEqual(buying.buy(self.row, progress=change)["state"], "failed_before_payment")
        self.assertEqual(self.fixture.posts("/payment"), [])

    def test_legacy_startup_actions_cannot_act_on_selected_buyer(self):
        with patch.dict(os.environ, {
            "MSJ_TELEGRAM_ENABLE_ON_START": "activate",
            "MSJ_TELEGRAM_REVIEW_ON_START": "review",
            "MSJ_TELEGRAM_RECONCILE_ON_START": "reconcile",
            "MSJ_TELEGRAM_ITEM_APPROVAL_ON_START": "123:1884:approval",
        }):
            self.assertIsNone(review.run_once())
            self.assertIsNone(review.run_enable_once())
            self.assertIsNone(review.run_reconciliation_once())
        self.assertTrue(autobuy.settings()["enabled"])
        self.fixture.network.assert_not_called()
        self.assertIsNone(review.load_review())
        self.assertIsNone(buying.result("123"))

    def test_different_role_cannot_reclaim_live_preparing_attempt(self):
        with accounts.account_scope("buyer"), buying._purchase_slot():
            self.assertTrue(buying.claim(self.row))
            with self.assertRaises(buyer.BuyerError) as error:
                buying.buy(self.row)
            self.assertEqual(error.exception.reason, "busy")
            self.assertEqual(buying.result("123")["state"], "preparing")
            self.assertEqual(self.roles, [])
        self.assertEqual(buying.buy(self.row)["state"], "paid")
        self.assertEqual(len(self.fixture.posts("/payment")), 1)

    def test_old_account_status_gets_are_bound_and_never_pay_again(self):
        with patch.dict(os.environ, {"MSJ_AUTOBUY_SELLER_USERNAME": ""}):
            self.fixture.payment = {"payment": {"status": "requires_action"}}
            self.assertEqual(buying.buy(self.row)["state"], "needs_action")
            self.assertEqual(watch.browser_checkout(time.time()), "checkout-123")
        self.assertIsNone(watch.browser_checkout(time.time()))
        self.assertEqual(buying.buy(self.row)["state"], "needs_action")
        self.assertEqual(len(self.fixture.posts("/payment")), 1)
        self.fixture.client.request.reset_mock()
        self.fixture.client.request.side_effect = [
            {"transaction": {"id": 456, "buyer_id": 88, "item_id": 123,
                             "purchase_id": "checkout-123"}},
            {"payment": {"status": "success"}},
        ]
        self.assertEqual(buying.check_payment("123")["state"], "paid")
        self.assertEqual(self.roles, ["buyer", "buyer"])
        self.assertTrue(all(c.args[0] == "GET" for c in self.fixture.client.request.call_args_list))

    def test_selected_account_payment_window_requires_pinned_identity(self):
        self.fixture.payment = {"payment": {"status": "requires_action"}}
        self.assertEqual(buying.buy(self.row)["state"], "needs_action")
        self.assertEqual(watch.browser_checkout(time.time()), "checkout-123")
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_seller SET username='changed'")
        self.assertIsNone(watch.browser_checkout(time.time()))
