import json
import time
import unittest
from contextlib import closing
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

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
            stage="sent", status="new", platform="vinted", found=None, sent=None, url=None, source=""):
        found = self.now - 5 if found is None else found
        sent = found if sent is None and stage == "sent" else sent
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                """INSERT INTO alert_outbox(item_id,query_id,search_name,content,title,price,
                      currency,url,found_at,sent_at,status,user_status,platform)
                   VALUES (?,?, 'Test search',?,?,?, 'GBP',?,?,?,?,?,?)""",
                (item_id, query, source, title, price, url or f"https://www.vinted.co.uk/items/{item_id}",
                 found, sent, stage, status, platform),
            )
            if details is not None:
                conn.execute("INSERT INTO vinted_alert_details VALUES (?,?)",
                             (item_id, json.dumps(details)))

    def guide(self, query_id, title, *, brand_id=None, cap=None):
        url = "https://www.vinted.co.uk/catalog?catalog[]=1904"
        if brand_id is not None:
            url += f"&brand_ids[]={brand_id}"
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE queries SET query=?,query_name=? WHERE id=?", (url, title, query_id))
            conn.execute(
                """INSERT INTO finder_buy_guides(query_id,guidance,display_name,style_alert_cap)
                   VALUES (?, ?, ?, ?)""",
                (query_id, "Check the named construction in the catalogue search.", title, cap),
            )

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

    def test_november_tab_is_private_and_uses_exact_delivery_dates(self):
        path = "/worth-a-look?collection=november-picks"
        self.assertEqual(self.client.get(path).status_code, 302)
        self.owner()
        zone = ZoneInfo("Europe/London")
        start = datetime(2026, 11, 22, tzinfo=zone).timestamp()
        end = datetime(2026, 11, 28, tzinfo=zone).timestamp()
        self.guide(1, "Genuine leather biker jackets")
        title = "Fitted genuine leather biker jacket"
        self.add("40001", title, found=start - 60, sent=start,
                 details={"home_discovery": {"source_role": "seller"}})
        self.add("40002", title, found=end - 60, sent=end - 1, query=1)
        self.add("40003", title, found=start - 60, sent=start - 1)
        self.add("40004", title, found=end - 60, sent=end)
        self.add("40005", title, found=start, stage="pending")
        self.add("40006", title, found=start, status="pass")
        self.add("40007", title, found=start, status="bought")
        self.add("40008", title, found=start, platform="ebay")
        self.add("40009", "Fitted leather biker jacket for recent picks")

        response = self.client.get(path + "&day=9999&page=999")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        body = response.get_data(as_text=True)
        self.assertIn('aria-current="page">22–27 Nov picks', body)
        self.assertIn("MSJ Home · 22 Nov · 00:00", body)
        self.assertIn("Saved search · 27 Nov · 23:59", body)
        self.assertIn('Fits <a href="/search/1">Genuine leather biker jackets</a>', body)
        for item_id in ("40001", "40002"):
            self.assertIn("www.vinted.co.uk/items/" + item_id, body)
        for item_id in ("40003", "40004", "40005", "40006", "40007", "40008", "40009"):
            self.assertNotIn("/items/" + item_id, body)

        recent = self.client.get("/worth-a-look").get_data(as_text=True)
        self.assertIn('aria-current="page">Recent picks', recent)
        self.assertIn("/items/40009", recent)
        self.assertNotIn("/items/40002", recent)
        self.assertIn("£3 for prep", recent)

    def test_november_margin_uses_completed_sales_and_five_pound_reserve(self):
        self.owner()
        found = datetime(2026, 11, 24, 12, tzinfo=ZoneInfo("Europe/London")).timestamp()
        self.guide(1, "155 Jane Norman - Knitwear and crochet boleros", brand_id=5415)
        self.guide(2, "Genuine leather biker jackets", cap=2500)
        self.guide(3, "Beaded evening halters")
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("INSERT INTO search_buying_guide(query_id,resale_low) VALUES (2,7000)")
        self.add("50001", "Jane Norman cerise crochet bolero", found=found, query=1,
                 details={"brand": "Jane Norman", "budget": {"item": 800, "total": 1100}})
        self.add("50002", "Jane Norman pink crochet bolero", found=found, query=1,
                 details={"brand": "Jane Norman", "budget": {"item": 800, "total": 1101}})
        self.add("50003", "Fitted genuine leather biker jacket", found=found, query=2)
        self.add("50004", "Fitted genuine leather biker jacket", found=found, price="22.00", query=2)
        self.add("50005", "Fitted genuine leather biker jacket with holes", found=found, query=2)
        self.add("50006", "Jean style jacket with leather look", found=found)
        self.add("50007", "Beaded draped silk halter", found=found, query=3, details={"brand": "Sample label"})
        sales = {"crochet_bolero:jane norman": [3600, 2], "beaded_halter": [7000, 2]}
        path = "/worth-a-look?collection=november-picks"
        with patch.dict("os.environ", {"MSJ_SHORTLIST_SALES": json.dumps(sales)}):
            profit = self.client.get(path + "&view=profit").get_data(as_text=True)
            all_picks = self.client.get(path).get_data(as_text=True)
        self.assertIn("/items/50001", profit)
        self.assertIn("From 2 similar completed sales", profit)
        self.assertIn("£20.00", profit)
        self.assertIn("a £5 reserve", profit)
        self.assertNotIn("Low end of your buying guide", all_picks)
        for item_id in ("50002", "50003", "50007"):
            self.assertIn("/items/" + item_id, all_picks)
            self.assertNotIn("/items/" + item_id, profit)
        self.assertLess(all_picks.index("/items/50001"), all_picks.index("/items/50003"))
        for item_id in ("50004", "50005", "50006"):
            self.assertNotIn("/items/" + item_id, all_picks)

    def test_november_standouts_require_close_match_to_a_saved_guide(self):
        self.owner()
        found = datetime(2026, 11, 25, 12, tzinfo=ZoneInfo("Europe/London")).timestamp()
        for query_id, title, brand_id in (
            (1, "Jane Norman - Knitwear and crochet boleros", 5415),
            (2, "Genuine leather biker jackets", None),
            (3, "Cop Copine - Asymmetric fitted tops", 3),
            (4, "Bebe - Mesh and asymmetric dress", 4),
            (5, "Desigual - Patchwork zip knit", 5),
            (6, "Karen Millen - Crochet cardigan", 6),
            (7, "Firetrap - Utility and funnel jackets", 6801),
            (8, "Motel Rocks - Asymmetric fitted tops", 8),
        ):
            self.guide(query_id, title, brand_id=brand_id)
        examples = (
            (1, "Jane Norman", "Cerise crochet bolero"),
            (2, "Mango", "Vintage fitted genuine-leather zip jacket"),
            (3, "Cop Copine", "Asymmetrical vest"),
            (4, "Bebe", "Red rhinestone cutout dress"),
            (5, "Desigual", "Patchwork zip knit"),
            (6, "Karen Millen", "Beaded crochet cardigan"),
            (7, "Firetrap", "Fitted funnel-neck biker jacket"),
        )
        for index, (query_id, brand, title) in enumerate(examples, 60001):
            self.add(str(index), title, found=found, query=query_id, details={"brand": brand})
        self.add("60008", "Funnel neck jacket", found=found, query=7, details={"brand": "Firetrap"})
        self.add("60009", "Black zip jacket #vintage #y2k", found=found, query=7, details={"brand": "Firetrap"})
        self.add("60010", "Ribbed asymmetric vest", found=found, query=8, details={"brand": "Motel Rocks"})
        self.add("60011", "Plain knit bolero", found=found, query=1, details={"brand": "Jane Norman"})
        self.add("60012", "Fitted funnel neck biker jacket", found=found, query=7, details={"brand": "Hollister"})
        body = self.client.get("/worth-a-look?collection=november-picks&view=standout").get_data(as_text=True)
        for index, (_, _, title) in enumerate(examples, 60001):
            with self.subTest(title=title):
                self.assertIn("/items/" + str(index), body)
        for item_id in range(60008, 60013):
            self.assertNotIn("/items/" + str(item_id), body)
        self.assertIn('Fits <a href="/search/7">Firetrap - Utility and funnel jackets</a>', body)
        self.assertIn("Fitted utility jacket", body)
        self.assertIn("Close style match", body)
        self.assertNotIn("Est. £20+ profit", body)
