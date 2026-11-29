import json
import time
import unittest
from contextlib import closing
from unittest.mock import patch

from test_search_controls import DatabaseFixture
from werkzeug.security import generate_password_hash

import search_settings
from web_ui_plugin.web_ui import create_app


class ShortlistTests(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.app = create_app({"TESTING": True, "SESSION_COOKIE_SECURE": False})
        self.client = self.app.test_client()
        self.now = time.time()

    def owner(self):
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE dashboard_auth SET password_hash=?",
                (generate_password_hash("offline test only"),),
            )
        with self.client.session_transaction() as session:
            session.update(owner=True, csrf="offline-shortlist")

    def add(self, item_id, title, *, query=None, price="8.00", details=None,
            stage="sent", status="new", platform="vinted", found=None, url=None, source=""):
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                """INSERT INTO alert_outbox(item_id,query_id,search_name,content,title,price,
                      currency,url,found_at,status,user_status,platform)
                   VALUES (?,?, 'Test search',?,?,?, 'GBP',?,?,?,?,?)""",
                (item_id, query, source, title, price, url or f"https://www.vinted.co.uk/items/{item_id}",
                 self.now - 5 if found is None else found, stage, status, platform),
            )
            if details is not None:
                conn.execute("INSERT INTO vinted_alert_details VALUES (?,?)",
                             (item_id, json.dumps(details)))

    def test_private_tab_uses_both_home_roles_and_saved_searches(self):
        forbidden = self.client.get("/worth-a-look")
        self.assertEqual(forbidden.status_code, 302)
        self.assertEqual(forbidden.location, "/login")
        self.owner()
        self.add("10001", "Oasis beaded fairy top", details={"home_discovery": {"source_role": "buyer"}})
        self.add("10002", "Real leather biker jacket", details={"home_discovery": {"source_role": "seller"}})
        self.add("10003", "Fitted pinstripe blazer", query=1)
        self.add("10004", "Pink lace halter", stage="pending")
        self.add("10005", "Printed fitted mesh top", status="bought")
        self.add("10006", "Asymmetric mesh midi skirt", platform="ebay")
        self.add("10007", "Shaped leather bomber", url="https://not-vinted.test/items/10007")
        self.add("10008", "Passed real leather bomber", status="pass")
        page = self.client.get("/worth-a-look")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers["Cache-Control"], "no-store")
        body = page.get_data(as_text=True)
        for name in ("Buying account Home", "MSJ Home", "Saved search", "Oasis beaded fairy top"):
            self.assertIn(name, body)
        for item_id in ("10004", "10005", "10006", "10007", "10008"):
            self.assertNotIn("/items/" + item_id, body)
        self.assertIn("Resale needed for £15 profit", body)
        self.assertIn('aria-current="page">Worth a look', body)

    def test_profit_uses_low_estimates_and_alert_cost_snapshot(self):
        self.owner()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("INSERT INTO search_buying_guide(query_id,resale_low,resale_high) VALUES (1,3100,9700)")
        self.add("20001", "Fitted leather biker jacket", query=1, price="8.00",
                 details={"budget": {"item": 800, "total": 1300}})
        self.add("20002", "Save the Queen floral graphic mesh top", price="9.00",
                 details={"brand": "Save the Queen!", "budget": {"item": 900, "total": 1199}})
        self.add("20003", "Fitted pinstripe blazer", query=1, price="8.00",
                 details={"budget": {"item": 800, "total": 1301}})
        self.add("20004", "Save the Queen floral graphic mesh top with holes",
                 details={"brand": "Save the Queen!"})
        with patch.dict("os.environ", {"MSJ_SHORTLIST_SALES": '{"graphic_mesh_top:save the queen":[3600,1]}'}):
            page = self.client.get("/worth-a-look?view=profit").get_data(as_text=True)
        self.assertIn("Est. £15+ profit", page)
        self.assertIn("Est. £20+ profit", page)
        self.assertIn("£15.00", page)
        self.assertIn("£21.01", page)
        self.assertIn("Low end of your buying guide", page)
        self.assertIn("From 1 similar completed sale", page)
        self.assertNotIn("/items/20003", page)
        self.assertNotIn("/items/20004", page)

    def test_style_filter_requires_evidence_for_high_street_and_excludes_oversize(self):
        self.owner()
        self.add("30001", "Bershka black bomber #vintage #y2k")
        self.add("30002", "Bershka vintage 2000s fitted funnel neck jacket with buckle")
        self.add("30003", "Zara 2000s-inspired fitted leather bomber")
        self.add("30004", "Vintage leather bomber", details={"size_title": "L / UK 16–18"})
        self.add("30005", "Original 1990s mesh floral top",
                 details={"description": "Very good. No stains or holes."})
        self.add("30006", "Vintage structured corset top", details={"condition": "Satisfactory"})
        self.add("30007", "Plain navy jumper #vintage #y2k")
        self.add("30008", "Vintage lace cami", found=self.now - 2 * 86400)
        body = self.client.get("/worth-a-look?view=vintage").get_data(as_text=True)
        self.assertIn("/items/30002", body)
        self.assertIn("/items/30005", body)
        for item_id in ("30001", "30003", "30004", "30006", "30007", "30008"):
            self.assertNotIn("/items/" + item_id, body)
