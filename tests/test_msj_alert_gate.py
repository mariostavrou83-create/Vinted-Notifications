"""Offline coverage for the account and source checks before Telegram delivery."""
import json
import os
import time
import unittest
from contextlib import closing

import alert_controls
import alert_delivery
import finder_connections as connections
import finder_incidents
import home_routing_delivery as delivery
import home_routing_store as routes
import search_settings
import test_msj_autobuy_ui as fixture
import vinted_alerts
import vinted_home_controls as home


class ListingGateTests(fixture.AccountFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        home.configure_sources("0")

    def test_unused_account_cannot_stop_or_reset_delivery(self):
        with closing(search_settings.connection()) as conn, conn:
            connections.mark_disconnected(conn, "buyer", self.now)
            self.assertTrue(connections.allows_listing(self.now, conn))
            conn.execute("UPDATE vinted_buyer SET verified_at=?", (self.now + 5,))
            self.assertTrue(connections.allows_listing(self.now, conn))
        home.configure_sources("1")
        self.assertFalse(connections.allows_listing(self.now))
        self.assertTrue(connections.allows_listing(self.now + 5))
        home.configure_sources("0")
        self.assertTrue(connections.allows_listing(self.now))
        os.environ.pop(fixture.FLAG)
        self.assertFalse(connections.allows_listing(self.now))
        with closing(search_settings.connection()) as conn, conn:
            connections.mark_disconnected(conn, "buyer", self.now + 6)
            self.assertEqual(connections.gate(conn)[0], ("buyer",))

    def test_seller_still_required_and_owner_pause_still_applies(self):
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE vinted_buyer SET session=NULL,verified_at=NULL")
            connections.mark_disconnected(conn, "seller", self.now)
            self.assertEqual(connections.gate(conn)[0], ("seller",))
            conn.execute("UPDATE vinted_seller SET verified_at=?", (self.now + 1,))
            self.assertFalse(connections.allows_listing(self.now, conn))
            conn.execute("""INSERT INTO alert_outbox(item_id,query_id,search_name,content,url,title,price,
                currency,found_at) VALUES('471',1,'Search','Listing','link','title','8','GBP',?)""", (self.now + 2,))
        leased = alert_delivery.claim(now=self.now + 3)
        self.assertTrue(vinted_alerts.prepare_listing(leased))
        alert_controls.set_paused("all", True)
        self.assertFalse(vinted_alerts.prepare_listing(leased))
        self.assertTrue(alert_controls.state("home").paused)
        self.assertTrue(alert_controls.state("search").paused)

    def test_disabling_separate_home_recovers_without_claiming_both_verified(self):
        home.configure_sources("1")
        with closing(search_settings.connection()) as conn, conn:
            connections.mark_disconnected(conn, "buyer", self.now)
        finder_incidents.check_health(self.now)
        home.configure_sources("0")
        finder_incidents.check_health(self.now + 1)
        with closing(search_settings.connection()) as conn:
            events = [json.loads(r[0]) for r in conn.execute(
                "SELECT value FROM parameters WHERE key GLOB ?", (finder_incidents.PREFIX + "*",))]
        recovered = [e["text"] for e in events if e["kind"] == "Listing alerts" and e["target"] == "alerts"]
        self.assertEqual(len(recovered), 1)
        self.assertIn("MSJ verified", recovered[0])
        self.assertNotIn("Both accounts", recovered[0])

    def test_routed_home_rechecks_source_and_keeps_independent_browser_origin(self):
        home.configure_sources("1")
        home.configure("1")
        now = time.time()
        with closing(search_settings.connection()) as conn, conn:
            owner = routes.owner_id(conn)
            conn.execute("INSERT INTO home_route_destinations(owner,id,label,chat) VALUES(?,'chat-test','Test',456)", (owner,))
            for source in (routes.ORIGINAL, "browser"):
                conn.execute("INSERT INTO home_route_sources(owner,id,label) VALUES(?,?,'Home')", (owner,source))
                conn.execute("INSERT INTO home_routes VALUES(?,?,'chat-test')", (owner,source))
            jobs = {}
            for item, role in (("701", "buyer"), ("702", "seller"), ("703", "buyer")):
                url = "https://www.vinted.co.uk/items/" + item
                if item == "703":
                    browser = routes.listing({"id": item, "title": "Coat", "url": url, "price_gbp": "8.00", "listed_at": now-5})
                    routes._queue(conn, owner, "browser", browser, now+175, routes._destinations(conn,owner), now)
                discovery = {"source_role":role, "observed_at":now, "expires_at":now+170}
                alert = {"url":url, "vinted_details":{"home_discovery":discovery}}
                routes.note_original(conn, item, "Coat", "8.00", "GBP", None, alert, now)
                job = dict(conn.execute("SELECT * FROM home_route_jobs WHERE item=?", (item,)).fetchone())
                self.assertEqual(delivery._destination(conn, job, now+1), ("chat-test", None))
                jobs[item] = job
        home.configure_sources("0")
        with closing(search_settings.connection()) as conn, conn:
            self.assertIsNone(delivery._destination(conn, jobs["701"], now+2))
            self.assertEqual(delivery._destination(conn, jobs["702"], now+2), ("chat-test", None))
            self.assertEqual(delivery._destination(conn, jobs["703"], now+2), ("chat-test", None))
            conn.execute("DELETE FROM home_routes WHERE source='browser'")
            self.assertIsNone(delivery._destination(conn, jobs["703"], now+2))
        home.configure("0")
        with closing(search_settings.connection()) as conn:
            self.assertIsNone(delivery._destination(conn, jobs["702"], now+2))
