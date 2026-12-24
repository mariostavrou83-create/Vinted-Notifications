"""Account selection and purchase authority with offline SQLite fixtures."""
import os
import unittest
from contextlib import closing
from unittest.mock import patch

from test_search_controls import DatabaseFixture
from search_settings import connection
import vinted_accounts as accounts
import vinted_autobuy as autobuy
import vinted_buyer as buyer
import vinted_session_recovery as recovery


class AutobuyRouting(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        select = patch.dict(os.environ, {"MSJ_AUTOBUY_SELLER_USERNAME": "Offline-Store"})
        select.start()
        self.addCleanup(select.stop)
        self.saved = {"cookies": {}}
        self.sealed = buyer.encrypt(self.saved)
        with closing(connection()) as conn, conn:
            conn.execute(
                "UPDATE vinted_buyer SET user_id='101', username='offline-store',session=?,"
                " verified_at=1, pickup_mode='saved', preferred_card_last4='1111'", (self.sealed,)
            )
            accounts.preserve_seller(conn)
            conn.execute("UPDATE vinted_offer_settings SET account_id='101'")
            conn.execute(
                "UPDATE vinted_buyer SET user_id='202',username='other',session=?,"
                "enabled=1, preferred_card_last4='2222',pickup_mode='nearest'",
                (buyer.encrypt({"cookies": {}}),)
            )

    def test_only_switch_is_carried_across_once(self):
        autobuy.configure()
        current = autobuy.settings()
        self.assertEqual((current["enabled"], current["user_id"], current["pickup_mode"],
                          current["preferred_card_last4"]), (1, "101", "saved", "1111"))
        self.assertEqual(buyer.settings()["user_id"], "202")
        with closing(connection()) as conn, conn:
            self.assertEqual(conn.execute("SELECT session FROM vinted_seller").fetchone()[0], self.sealed)
            conn.execute("UPDATE vinted_seller SET enabled=0")
        autobuy.configure()
        self.assertFalse(autobuy.settings()["enabled"])
        self.assertEqual(buyer.settings()["preferred_card_last4"], "2222")

    def test_disabled_stays_off(self):
        with closing(connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer SET enabled=0")
        autobuy.configure()
        self.assertFalse(autobuy.settings()["enabled"])

    def test_mismatch_or_missing_session_never_falls_back(self):
        for field in ("username='wrong'", "user_id='303'", "verified_at=NULL", "session=NULL"):
            with self.subTest(field=field), closing(connection()) as conn:
                with conn:
                    conn.execute("UPDATE vinted_seller SET username='offline-store', user_id='101', "
                                 "verified_at=1,session=?", (self.sealed,))
                    conn.execute("UPDATE vinted_seller SET " + field)
                autobuy.configure()
                self.assertFalse(autobuy.settings()["connected"])
                with self.assertRaises(buyer.BuyerError):
                    autobuy.scoped(lambda: self.fail("unverified route"))()

    def test_no_permissions_leak_to_offers_or_other_clients(self):
        autobuy.configure()
        with accounts.account_scope("seller"):
            seller = buyer.Client(self.saved)
            self.addCleanup(seller.session.close)
        seller.bind_verified_session("101", self.sealed, self.saved)
        with self.assertRaisesRegex(buyer.BuyerError, "selling connection"):
            seller.request("POST", "/api/v2/purchases/123/checkout/payment")

        @autobuy.scoped
        def purchase():
            self.assertTrue(autobuy.in_purchase())
            self.assertEqual(accounts.current_role(), "seller")
            self.assertFalse(autobuy.can_submit(seller, "POST", "/api/v2/purchases/123/checkout/payment"))
            with patch.object(buyer.Client, "identity", return_value=("101", "offline-store")):
                client = buyer.connected_client()
            self.addCleanup(client.session.close)
            self.assertTrue(autobuy.can_submit(client, "POST", "/api/v2/purchases/123/checkout/payment"))
            self.assertFalse(autobuy.can_submit(seller, "POST", "/api/v2/purchases/123/checkout/payment"))
            with closing(connection()) as conn, conn:
                conn.execute("UPDATE vinted_seller SET enabled=0")
            self.assertFalse(autobuy.can_submit(client, "POST", "/api/v2/purchases/123/checkout/payment"))
            self.assertTrue(autobuy.can_submit(client, "PUT", "/api/v2/purchases/123/checkout"))
            self.assertFalse(autobuy.can_submit(client, "POST", "/api/v2/payments/123"))
            return client

        client = purchase()
        self.assertFalse(autobuy.in_purchase())
        self.assertFalse(autobuy.can_submit(client, "POST", "/api/v2/purchases/123/checkout/payment"))
        self.assertEqual(accounts.current_role(), "buyer")

    def test_same_identity_reconnect_keeps_switch_and_legacy_recovery_stays_off(self):
        autobuy.configure()
        with accounts.account_scope("seller"):
            buyer.reserve_connection_attempt()
            client = buyer.Client(self.saved)
            self.addCleanup(client.session.close)
            with patch.object(client, "identity", return_value=("101", "offline-store")):
                buyer.save_connected(client)
        self.assertTrue(autobuy.settings()["enabled"])
        with patch.dict(os.environ, {"MSJ_BUYER_RECOVERY_ON_LINK": "some-older-release"}):
            self.assertIsNone(recovery.recovery_release())
