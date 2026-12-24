"""MSJ Autobuy routing with real local SQLite and offline Flask/Telegram fixtures."""
import json
import os
import time
import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from lxml import html
import test_dashboard
from test_search_controls import DatabaseFixture

import finder_connections
import finder_incidents
import search_settings
import telegram_reconnect
import vinted_accounts
import vinted_home_controls
from web_ui_plugin.web_ui import create_app

FLAG = "MSJ_AUTOBUY_SELLER_USERNAME"
DEVICE = {"color_depth": 24, "java_enabled": False, "language": "en-GB",
          "screen_height": 900, "screen_width": 1440, "timezone_offset": 0}


class AccountFixture(DatabaseFixture):
    def setUp(self):
        super().setUp()
        self.now = time.time()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("""UPDATE vinted_buyer SET user_id='111',username='offline-msj',
                        session=?,verified_at=?,enabled=1,pickup_mode='nearest',preferred_card_last4='1111'""",
                         (b"offline-seller", self.now - 30))
            vinted_accounts.preserve_seller(conn)
            conn.execute("UPDATE vinted_seller SET enabled=1 WHERE id=1")
            conn.execute("""UPDATE vinted_buyer SET user_id='222',username='offline-home',
                        session=?,enabled=0,pickup_mode='saved',preferred_card_last4='2222'""",
                         (b"offline-home",))
        flag = patch.dict(os.environ, {FLAG: "offline-msj", "DASHBOARD_URL": "https://finder.example"})
        flag.start()
        self.addCleanup(flag.stop)


class AutobuyPageTests(AccountFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.app = create_app({"TESTING": True, "SESSION_COOKIE_SECURE": False})
        self.client = self.app.test_client()
        test_dashboard.DashboardTests.owner(self)

    def page(self, path="/connections"):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        return html.fromstring(response.data)

    def test_card_settings_and_standby_follow_msj(self):
        with patch("vinted_pickup_policy.required_point", return_value=None):
            page = self.page()
        card = page.xpath('//section[@id="vinted-buying"]')[0].text_content()
        self.assertIn("offline-msj", card)
        self.assertNotIn("offline-home", card)
        self.assertIn("Buying permission on", card)
        self.assertTrue(page.xpath('//input[@name="buyer_enabled" and @checked]'))
        self.assertEqual(page.xpath('//input[@name="buyer_card_last4"]/@value'), ["1111"])
        self.assertEqual(page.xpath('//select[@name="buyer_pickup_mode"]/option[@selected]/@value'), ["nearest"])
        self.assertEqual(page.xpath('//input[@name="autobuy_role"]/@value'), ["seller"])
        self.assertTrue(page.xpath('//form[@data-buyer-settings]//input[@name="buyer_browser_info" and @data-buyer-browser]'))
        self.assertIn("MSJ Vinted account", self.page("/connections/payment-window").text_content())

    def test_reconnect_uses_seller_and_leaves_separate_home_on_buyer(self):
        for service, username, role in (("autobuy", "offline-msj", "seller"),
                                        ("alerts-buyer", "offline-home", "buyer"),
                                        ("offers", "offline-msj", "seller")):
            path = "/connections?reconnect=" + service
            form = self.page(path)
            self.assertEqual(form.xpath('//main//button[@name="action"]/@value'),
                             [role + "_recheck", role + "_session_records", role + "_signin"])
            self.assertIn(username, form.xpath('//main')[0].text_content())
            wrong = "buyer" if role == "seller" else "seller"
            with patch("vinted_seller.check_saved_connection") as seller, patch("vinted_buyer.check_saved_connection", return_value="Verified") as buyer:
                payload = {"action": wrong + "_recheck", "csrf": "offline-csrf"}
                self.assertEqual(self.client.post(path, data=payload).status_code, 400)
                payload["action"] = role + "_recheck"
                self.assertIn(self.client.post(path, data=payload).status_code, (302, 303))
                (seller if role == "seller" else buyer).assert_called_once_with(solve_challenges=False)
                (buyer if role == "seller" else seller).assert_not_called()

    def test_settings_save_only_changes_msj_preferences(self):
        payload = {"csrf": "offline-csrf", "action": "buyer_limits", "autobuy_role": "seller",
                   "buyer_card_last4": "3333", "buyer_browser_info": json.dumps(DEVICE), "buyer_pickup_mode": "saved"}
        self.client.post("/connections", data=payload)
        with closing(search_settings.connection()) as conn:
            fields = "enabled,pickup_mode,preferred_card_last4,browser_info,session"
            msj = conn.execute(f"SELECT {fields} FROM vinted_seller").fetchone()
            home = conn.execute(f"SELECT {fields} FROM vinted_buyer").fetchone()
        self.assertEqual(tuple(msj[:3]), (0, "saved", "3333"))
        self.assertEqual(json.loads(msj[3]), DEVICE)
        self.assertEqual(msj[4], b"offline-seller")
        self.assertEqual(tuple(home[:3]), (0, "saved", "2222"))
        self.assertEqual(home[4], b"offline-home")

    def test_stale_tab_prevents_changing_other_accounts_settings(self):
        with patch("vinted_autobuy.save_limits") as save:
            payload = {"csrf": "offline-csrf", "action": "buyer_limits", "buyer_enabled": "yes"}
            self.client.post("/connections", data=payload)
            self.client.post("/connections", data=dict(payload, autobuy_role="buyer"))
            os.environ.pop(FLAG)
            self.client.post("/connections", data=dict(payload, autobuy_role="seller"))
            save.assert_not_called()

    def test_flag_off_keeps_legacy_role_and_settings(self):
        os.environ.pop(FLAG)
        self.assertEqual(finder_connections.SERVICE_TARGETS["autobuy"][1], "buyer")
        page = self.page()
        self.assertEqual(page.xpath('//input[@name="buyer_card_last4"]/@value'), ["2222"])
        self.assertFalse(page.xpath('//input[@name="buyer_enabled" and @checked]'))
        self.assertTrue(self.page("/connections?reconnect=autobuy").xpath('//button[@value="buyer_recheck"]'))

    def test_home_hold_follows_selected_accounts(self):
        with closing(search_settings.connection()) as conn, conn:
            finder_connections.mark_disconnected(conn, "buyer", self.now)
        for enabled in ("0", "1", "0"):
            vinted_home_controls.configure_sources(enabled)
            page = self.page()
            self.assertEqual(bool(page.xpath('//div[@class="connection-hold"]')), enabled == "1")
            self.assertEqual(bool(page.xpath('//a[contains(@href,"reconnect=alerts-buyer")]')), enabled == "1")


class AutobuyIncidentTests(AccountFixture, unittest.IsolatedAsyncioTestCase):
    async def test_msj_health_is_independent_of_home_credentials(self):
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer_access SET stage='identity',reason='credentials',checked=?", (self.now,))
            signals = finder_incidents.observe(conn, self.now, self.now)[0]
            self.assertEqual(signals["Autobuy account"][0], "")
            conn.execute("UPDATE vinted_seller_access SET stage='identity',reason='credentials',checked=?", (self.now,))
            signals = finder_incidents.observe(conn, self.now, self.now)[0]
            code, text, target = signals["Autobuy account"]
            self.assertEqual((code, target), ("credentials", "reconnect"))
            self.assertIn("MSJ", text)
            self.assertEqual(finder_incidents.target_url(target), "https://finder.example/connections?reconnect=autobuy")

    async def test_listing_disconnect_and_autobuy_reconnect_differ(self):
        vinted_home_controls.configure_sources("1")
        with closing(search_settings.connection()) as conn, conn:
            finder_connections.mark_disconnected(conn, "buyer", self.now)
        finder_incidents.check_health(self.now)
        with closing(search_settings.connection()) as conn:
            events = [json.loads(row[0]) for row in conn.execute(
                "SELECT value FROM parameters WHERE key GLOB ?", (finder_incidents.PREFIX + "*",))]
        self.assertIn("home_reconnect", [e["target"] for e in events if e["kind"] == "Listing alerts"])
        self.assertEqual(finder_incidents.target_url("home_reconnect"),
                         "https://finder.example/connections?reconnect=alerts-buyer")
        self.assertIn("MSJ", telegram_reconnect.check_button("autobuy").text)
        for service, expected in (("autobuy", "seller"), ("alerts-buyer", "buyer")):
            owner = SimpleNamespace(id=123, type="private", is_bot=False)
            query = SimpleNamespace(data="finder:reconnect:" + service, answer=AsyncMock(),
                                    message=SimpleNamespace(reply_text=AsyncMock()))
            update = SimpleNamespace(effective_chat=owner, effective_user=owner, callback_query=query)
            with patch("vinted_seller.check_saved_connection") as sell, patch("vinted_buyer.check_saved_connection") as buy:
                await telegram_reconnect.check(update, None)
                self.assertEqual(sell.call_count, int(expected == "seller"))
                self.assertEqual(buy.call_count, int(expected == "buyer"))
