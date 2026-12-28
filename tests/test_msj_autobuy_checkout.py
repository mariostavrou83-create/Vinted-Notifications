"""Offline account-switch checks using isolated SQLite and a simulated Vinted client."""

import copy
import json
import os
import time
import unittest
from contextlib import closing
from unittest.mock import patch

import test_vinted_telegram_review as review_fixture
from test_vinted_buying import DEVICE, web_checkout
from test_vinted_checkout_preferences import pickup_data

import search_settings
import vinted_accounts as accounts
import vinted_autobuy as autobuy
import vinted_buyer as buyer
import vinted_buying as buying
import vinted_payment_watch as watch
import vinted_telegram_review as review


class SelectedBuyerTests(unittest.TestCase):
    def setUp(self):
        self.real_connect = buyer.connected_client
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
        self.response = response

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

    def setup_collection(self):
        self.fixture.stack.enter_context(
            patch.dict(
                os.environ,
                {
                    "MSJ_AUTOBUY_PRICE_POLICY": "postage_under_5",
                    "MSJ_INPOST_POINT_CODE": "TEST-SHOP",
                    "MSJ_INPOST_POINT_NAME": "Example Shop",
                    "MSJ_INPOST_POINT_POSTCODE": "AA1 1AA",
                },
            )
        )
        self.delivery = pickup_data()
        self.point = self.delivery["shipping_points"][0]["point"]
        self.point.update(
            code="TEST-SHOP",
            name="Example Shop",
            postcode="AA11AA",
            carrier_name="InPost",
        )
        self.loaded = web_checkout()
        components = self.loaded["components"]
        components["shipping_address"]["address"].update(
            country_code="GB", coordinates={"latitude": 51.0, "longitude": -0.1}
        )
        components["shipping_pickup_details"]["shipping_order_id"] = 300
        self.build = copy.deepcopy(self.loaded)
        self.build["checksum"] = "build-only"
        self.selected = copy.deepcopy(self.loaded)
        self.selected["checksum"] = "confirmed-selection"
        self.selected["components"]["shipping_pickup_details"]["pickup_details"].update(
            shipping_point=copy.deepcopy(self.point),
            selected_rate_uuid=self.point["rate_uuid"],
        )
        self.puts = []
        self.lookups = 0
        previous = self.fixture.client.request.side_effect

        def request(method, path, body=None, **kwargs):
            if path.endswith("/checkout/build"):
                self.assertTrue(autobuy.can_submit(self.fixture.client, method, path))
                return {"checkout": copy.deepcopy(self.build)}
            if path.endswith("/nearby_pickup_points"):
                self.assertEqual(method, "GET")
                self.assertIn("/300/", path)
                self.lookups += 1
                return copy.deepcopy(self.delivery)
            if method == "PUT":
                self.assertTrue(autobuy.can_submit(self.fixture.client, method, path))
                self.puts.append(body["components"])
                if not body["components"].get("shipping_pickup_details"):
                    return {"checkout": copy.deepcopy(self.loaded)}
                if isinstance(self.selected, Exception):
                    raise self.selected
                return {"checkout": copy.deepcopy(self.selected)}
            return previous(method, path, body)

        self.fixture.client.request.side_effect = request

    def test_one_refresh_with_live_pickup_uses_only_the_final_payment_checksum(self):
        self.setup_collection()
        self.assertEqual(buying.buy(self.row)["state"], "paid")
        self.assertEqual(buying.buy(self.row)["state"], "paid")
        self.assertEqual(self.lookups, 1)
        self.assertEqual(
            self.puts,
            [
                {
                    "additional_service": {},
                    "payment_method": {},
                    "shipping_address": {},
                    "shipping_pickup_options": {"pickup_type": "pickup"},
                    "shipping_pickup_details": {
                        "rate_uuid": "far-rate",
                        "point_code": "TEST-SHOP",
                        "point_uuid": "far-point",
                    },
                }
            ],
        )
        payments = self.fixture.posts("/payment")
        self.assertEqual(len(payments), 1)
        self.assertEqual(payments[0].args[2]["checksum"], "confirmed-selection")

    def test_already_selected_shop_still_gets_a_fresh_quote(self):
        self.setup_collection()
        self.build["components"] = copy.deepcopy(self.selected["components"])
        self.assertEqual(buying.buy(self.row)["state"], "paid")
        self.assertEqual(self.lookups, 1)
        self.assertEqual(len(self.puts), 1)
        self.assertEqual(
            self.fixture.posts("/payment")[0].args[2]["checksum"], "confirmed-selection"
        )

    def test_partial_build_keeps_full_load_and_existing_selection(self):
        self.setup_collection()
        self.build["components"].pop("shipping_address")
        self.assertEqual(buying.buy(self.row)["state"], "paid")
        self.assertEqual(len(self.puts), 2)
        self.assertTrue(all(value == {} for value in self.puts[0].values()))
        self.assertEqual(
            self.puts[1]["shipping_pickup_details"]["point_code"], "TEST-SHOP"
        )
        self.assertEqual(self.lookups, 1)
        self.assertEqual(len(self.fixture.posts("/payment")), 1)

    def test_combined_refresh_requires_fresh_item_delivery_address_and_price(self):
        self.setup_collection()
        original = self.selected
        for field, change in (
            ("checkout", lambda c: c.update(id="different")),
            ("checksum", lambda c: c.pop("checksum")),
            (
                "item",
                lambda c: c["components"]["order_summary_v2"]["order_items"][0].update(
                    id=555
                ),
            ),
            (
                "price",
                lambda c: c["components"]["order_summary_v2"]["order_items"][0][
                    "pricing"
                ]["final_price"].update(amount="15.01"),
            ),
            ("button", lambda c: c["components"].pop("pay_button_v2")),
            (
                "country",
                lambda c: c["components"]["shipping_address"]["address"].update(
                    country_code="FR"
                ),
            ),
            (
                "address",
                lambda c: c["components"]["shipping_address"]["address"].update(id=91),
            ),
            (
                "order",
                lambda c: c["components"]["shipping_pickup_details"].update(
                    shipping_order_id=456
                ),
            ),
            (
                "shop",
                lambda c: c["components"]["shipping_pickup_details"]["pickup_details"][
                    "shipping_point"
                ].update(code="elsewhere"),
            ),
            (
                "rate",
                lambda c: c["components"]["shipping_pickup_details"][
                    "pickup_details"
                ].update(selected_rate_uuid="unverified"),
            ),
            (
                "postage",
                lambda c: c["components"]["order_summary_v2"].update(
                    shipping={"amount": "5.00", "currency_code": "GBP"}
                ),
            ),
            (
                "expired",
                lambda c: c["components"]["payment_method"]["selected_payment_method"][
                    "credit_card"
                ].update(expired=True),
            ),
        ):
            with self.subTest(field=field):
                self.selected = copy.deepcopy(original)
                change(self.selected)
                self.puts.clear()
                outcome = buying.buy(self.row)
                self.assertEqual(outcome["state"], "failed_before_payment")
                self.assertEqual(len(self.puts), 1)
                self.assertFalse(self.fixture.posts("/payment"))

    def test_uncertain_selection_stops_with_no_repeat_or_payment(self):
        self.setup_collection()
        self.selected = buyer.BuyerError("No response", reason="network")
        self.assertEqual(buying.buy(self.row)["state"], "failed_before_payment")
        self.assertEqual(len(self.puts), 1)
        self.assertFalse(self.fixture.posts("/payment"))

    def test_stop_during_collection_lookup_blocks_refresh_and_payment(self):
        from vinted_purchase_control import PurchaseControl, bind_control

        self.setup_collection()
        control = PurchaseControl("123")
        lookup = buying.nearest_pickup

        def stop_after_lookup(*args, **kwargs):
            point = lookup(*args, **kwargs)
            self.assertEqual(control.stop(), "stopping")
            return point

        with (
            bind_control(control),
            patch.object(buying, "nearest_pickup", side_effect=stop_after_lookup),
        ):
            self.assertEqual(buying.buy(self.row)["state"], "cancelled")
        self.assertEqual(self.lookups, 1)
        self.assertFalse(self.puts)
        self.assertFalse(self.fixture.posts("/payment"))

    def test_payment_still_pending_after_combined_update_is_not_replayed(self):
        self.setup_collection()
        self.fixture.payment = buyer.BuyerError(
            "Unknown payment outcome", reason="network"
        )
        self.assertEqual(buying.buy(self.row)["state"], "unknown")
        self.assertEqual(buying.buy(self.row)["state"], "unknown")
        self.assertEqual(len(self.puts), 1)
        self.assertEqual(len(self.fixture.posts("/payment")), 1)

    def test_msj_purchase_reuses_verified_session_without_starting_offer_browser(self):
        events = []
        with (
            patch.dict(os.environ, {"MSJ_OFFERS_NATIVE_INQUIRIES": "1"}),
            patch("vinted_offer_browser.prepare_worker") as prepare,
            patch("vinted_offer_browser.create") as create,
        ):
            self.assertEqual(
                buying.buy(self.row, progress=events.append)["state"], "paid"
            )
            self.assertEqual(buying.buy(self.row)["state"], "paid")
        prepare.assert_not_called()
        create.assert_not_called()
        self.assertEqual(self.roles, ["seller"])
        self.assertEqual(
            events[3:6],
            ["requesting_purchase", "checking_purchase", "opening_checkout"],
        )
        self.assertEqual(
            [c.args for c in self.fixture.client.request.call_args_list[:2]],
            [
                (
                    "POST",
                    "/messaging/main/inquiries",
                    {"item_ids": ["123"], "receiver_id": "100"},
                ),
                ("GET", "/messaging/main/conversations/7001"),
            ],
        )
        self.assertEqual(len(self.fixture.posts("/inquiries")), 1)
        self.assertEqual(len(self.fixture.posts("/payment")), 1)

    def test_msj_inquiry_refusal_never_switches_transport_account_or_retries(self):
        self.fixture.client.request.side_effect = buyer.BuyerError(
            "Declined", status=403, reason="forbidden"
        )
        with (
            patch.dict(os.environ, {"MSJ_OFFERS_NATIVE_INQUIRIES": "1"}),
            patch("vinted_offer_browser.create") as create,
        ):
            outcome = buying.buy(self.row)
        self.assertEqual(outcome["state"], "failed_before_payment")
        self.assertEqual(outcome["reason"], "forbidden")
        create.assert_not_called()
        self.assertEqual(self.roles, ["seller"])
        self.fixture.client.request.assert_called_once_with(
            "POST",
            "/messaging/main/inquiries",
            {"item_ids": ["123"], "receiver_id": "100"},
        )

    def test_msj_real_client_one_session_including_checkout_and_slow_payment(self):
        from test_vinted_network import response
        from test_vinted_page_data import next_data, purchase_item

        saved = {
            "cookie_records": [
                {
                    "name": "access_token_web",
                    "value": "fictional-test-session",
                    "domain": ".vinted.co.uk",
                }
            ]
        }
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_seller SET session=?,network=NULL WHERE id=1",
                (buyer.encrypt(saved),),
            )
        sessions, paths = [], []
        elapsed = [0.0]

        def request(session, method, url, **kwargs):
            sessions.append(session)
            path = url.removeprefix(buyer.BASE).removeprefix(buyer.PICKUP_BASE)
            paths.append(path)
            elapsed[0] += 3.0
            if path == "/api/v2/users/current":
                return response(data={"user": {"id": 99, "login": "owner"}})
            if path == "/items/123":
                return response(text=next_data(purchase_item(seller_id="100")))
            if path.startswith("/messaging/"):
                self.assertEqual(url, buyer.PICKUP_BASE + path)
            if path == "/messaging/main/inquiries":
                self.assertEqual(
                    kwargs["json"], {"item_ids": ["123"], "receiver_id": "100"}
                )
                return response(
                    data={
                        "conversation_id": "7001",
                        "read_after_write_token": "test-only",
                    }
                )
            if path == "/messaging/main/conversations/7001":
                self.assertEqual(
                    kwargs["headers"]["Read-After-Write-Token"], "test-only"
                )
            if path.endswith("/payment"):
                self.assertEqual(buying.result("123")["state"], "paying")
            return response(data=self.response(method, path, kwargs.get("json")))

        with (
            patch.dict(os.environ, {"MSJ_OFFERS_NATIVE_INQUIRIES": "1"}),
            patch.object(buyer, "connected_client", self.real_connect),
            patch("vinted_offer_browser.create") as native,
            patch("requests.Session.request", autospec=True, side_effect=request),
            patch("time.monotonic", side_effect=lambda: 1000.0 + elapsed[0]),
        ):
            outcome = buying.buy(self.row)
            self.assertEqual(outcome["state"], "paid", outcome.get("message"))
            self.assertEqual(buying.buy(self.row)["state"], "paid")
        self.assertGreater(elapsed[0], 15)
        native.assert_not_called()
        self.assertTrue(all(session is sessions[0] for session in sessions))
        self.assertEqual(
            paths,
            [
                "/api/v2/users/current",
                "/items/123",
                "/messaging/main/inquiries",
                "/messaging/main/conversations/7001",
                "/api/v2/purchases/checkout/build",
                "/api/v2/purchases/checkout-123/checkout",
                "/api/v2/purchases/checkout-123/checkout/payment",
            ],
        )

    def test_session_change_during_msj_inquiry_stops_before_build(self):
        def changed(method, path, body):
            with closing(search_settings.connection()) as conn, conn:
                conn.execute(
                    "UPDATE vinted_seller SET session=?",
                    (buyer.encrypt({"changed": True}),),
                )
            return {"conversation_id": "7001"}

        self.fixture.client.request.side_effect = changed
        with patch.dict(os.environ, {"MSJ_OFFERS_NATIVE_INQUIRIES": "1"}):
            outcome = buying.buy(self.row)
        self.assertEqual(outcome["state"], "failed_before_payment")
        self.assertEqual(outcome["reason"], "account_changed")
        self.fixture.client.request.assert_called_once()
        self.assertEqual(self.fixture.posts("/payment"), [])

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
