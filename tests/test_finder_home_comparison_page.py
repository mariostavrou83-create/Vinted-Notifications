import json
import time
import unittest
from contextlib import closing
from unittest.mock import patch

from werkzeug.security import generate_password_hash

import search_settings
import vinted_home_comparison as comparison
from test_search_controls import DatabaseFixture
from web_ui_plugin.web_ui import create_app


class FinderHomeComparisonPageTests(DatabaseFixture, unittest.TestCase):
    def test_trial_page_requires_owner_and_shows_only_supported_buyer_only_picks(self):
        app = create_app({"TESTING": True, "SESSION_COOKIE_SECURE": False})
        client = app.test_client()
        path = "/vinted-home/comparison"
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE dashboard_auth SET password_hash=?",
                         (generate_password_hash("offline test only"),))
        self.assertEqual(client.get(path).location, "/login")
        client.post(path, data={"action": "start"})
        self.assertEqual(comparison.report()["state"], "idle")

        with client.session_transaction() as session:
            session.update(owner=True, csrf="comparison-test")
        self.assertEqual(client.post(path, data={"action": "start"}).status_code, 400)
        self.assertEqual(client.post(path, data={"action": "start", "csrf": "comparison-test"}).status_code, 302)
        now = time.time()
        comparison.observe("buyer", [], seen_at=now)

        def item(item_id, title, price):
            return {
                "id": item_id, "title": title, "url": f"/items/{item_id}",
                "brand_title": "Jane Norman", "size_title": "S",
                "price": {"amount": price, "currency_code": "GBP"},
            }

        buy = item(401, "Cerise crochet bolero", 5)
        overlap = item(402, "Pink crochet bolero", 5)
        costly = item(403, "Black crochet bolero", 24)
        generic = item(404, "Cable knit jumper", 2)
        comparison.observe("buyer", [buy, overlap, costly, generic], seen_at=now + 1)
        comparison.observe("seller", [overlap], seen_at=now + 1)
        refs = json.dumps({"crochet_bolero:jane norman": [3300, 2], "cable_knit": [3300, 2]})
        with patch.dict("os.environ", {"MSJ_SHORTLIST_SALES": refs}):
            response = client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIn(b"/items/401", response.data)
        for item_id in ("402", "403", "404"):
            self.assertNotIn(f"/items/{item_id}".encode(), response.data)
        self.assertIn(b"Awaiting first readable page", response.data)
        client.post(path, data={"action": "stop", "csrf": "comparison-test"})
        self.assertEqual(comparison.report()["state"], "stopped")
