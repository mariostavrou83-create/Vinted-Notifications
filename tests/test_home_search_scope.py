"""Keep Home guidance independent of the saved-search-only selection."""

import json
import os
import unittest
from contextlib import closing
from types import MappingProxyType
from unittest.mock import patch

import home_search_scope as scope
import original_search_selection
import search_settings
import vinted_alerts
import vinted_budget
import vinted_home_monitor as home
from test_search_controls import DatabaseFixture
from vinted_buyer import BuyerError


class HomeSearchScopeTests(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(
            os.environ, MSJ_INDIVIDUAL_SEARCHES="1", MSJ_ORIGINAL_URL_SELECTION="40-50"
        ))
        self.conn = self.enterContext(closing(search_settings.connection()))
        with self.conn as conn:
            conn.executemany(
                "INSERT INTO queries(id,query,query_name) VALUES(?,?,?)",
                [(key, f"https://www.vinted.co.uk/catalog?search_text=test{key}", f"Search {key}")
                 for key in range(45, 179)],
            )
            conn.execute("INSERT INTO dashboard_media VALUES('pic',X'11',NULL,0)")
            conn.executemany(
                "INSERT INTO search_dashboard(query_id,reference_id) VALUES(?,'pic')",
                [(key,) for key in range(41, 175)],
            )
            conn.executemany(
                "INSERT INTO search_platforms(query_id,ebay_enabled) VALUES(?,1)",
                [(key,) for key in range(41, 51)],
            )
            conn.execute("INSERT INTO vinted_home_guides VALUES(175,'home')")
            conn.execute("INSERT INTO search_dashboard(query_id,paused) VALUES(176,1)")
            conn.execute("INSERT INTO search_dashboard(query_id,archived) VALUES(177,1)")
            conn.execute("INSERT INTO search_platforms(query_id,vinted_enabled) VALUES(178,0)")
            conn.execute("UPDATE queries SET query=? WHERE id=41", (
                "https://www.vinted.co.uk/catalog?search_text=top&catalog[]=12&price_to=10",
            ))
            conn.execute("INSERT INTO search_buying_guide(query_id,max_buy,resale_low,resale_high) "
                         "VALUES(41,1000,2500,3000)")
            conn.execute("INSERT INTO vinted_search_budgets(query_id,max_total) VALUES(41,1500)")
            conn.execute("INSERT INTO parameters(key,value) VALUES('home_monitor_enabled','1')")
        self.expected_home = set(range(1, 176))
        self.before_home = {row[0] for row in search_settings.active_queries(include_home=True)}
        result = original_search_selection.apply_once()
        self.assertTrue(result["applied"])
        self.assertEqual(result["paused"], 134)
        self.now = 1000

    def home_ids(self):
        return {search["id"] for search in scope.active_searches()}

    def outbox(self, item_id="500"):
        row = self.conn.execute("SELECT * FROM alert_outbox WHERE item_id=?", (item_id,)).fetchone()
        return dict(row) if row else None

    def details(self, item_id="500"):
        return json.loads(self.conn.execute(
            "SELECT payload FROM vinted_alert_details WHERE item_id=?", (item_id,)
        ).fetchone()[0])

    def queue_home(self):
        item = {
            "id": "500", "title": "Fitted vintage top", "category_ids": ["1904", "4", "12"],
            "url": "https://www.vinted.co.uk/items/500-top",
            "price": {"amount": "5.00", "currency_code": "GBP"},
            "brand_title": "Test", "size_title": "S",
            "description": "Fitted vintage top in very good condition",
            "description_complete": True,
            "photos": ["https://images1.vinted.net/t/01_123_photo/123.jpg"],
        }
        age = {"verified": True, "checked_at": self.now, "max_age_seconds": 60}
        worker = home.Monitor(clock=lambda: self.now)
        worker.notify_item(item, age, "seller", [scope.get_search(41)], enrich=False)
        row = self.outbox()
        self.assertIsNotNone(row)
        self.assertEqual(row["query_id"], 41)
        self.assertEqual(row["reference_id"], "pic")
        self.assertEqual(worker.counts["seller"]["matched"], 1)
        with self.conn as conn:
            conn.execute("UPDATE alert_outbox SET lease_token='lease' WHERE item_id='500'")
        return dict(self.outbox(), kind="listing")

    def delivery_context(self):
        self.enterContext(patch("finder_connections.allows_listing", return_value=True))
        self.enterContext(patch("home_routing_store.native_allowed", return_value=True, create=True))
        self.enterContext(patch.object(vinted_alerts.time, "time", return_value=self.now + 1))

    def test_restores_all_134_home_guides_without_reenabling_saved_polling(self):
        self.assertEqual(self.before_home, self.expected_home)
        self.assertEqual(self.home_ids(), self.before_home)
        self.assertEqual({row[0] for row in search_settings.active_queries()}, set(range(1, 41)))
        self.assertEqual({row[0] for row in search_settings.active_queries(include_home=True)},
                         set(range(1, 41)) | {175})
        self.assertEqual(scope.selection()[41], (0, 1))
        self.assertEqual(scope.selection()[51], (0, 0))
        self.assertEqual(len(scope.selection()), 134)
        dual = search_settings.get_search(41)
        single = search_settings.get_search(51)
        self.assertEqual((dual["paused"], dual["vinted_enabled"], dual["ebay_enabled"]), (0, 0, 1))
        self.assertEqual((single["paused"], single["vinted_enabled"]), (1, 1))
        for key in (41, 51):
            restored = scope.get_search(key)
            self.assertEqual((restored["paused"], restored["vinted_enabled"]), (0, 1))
        self.assertEqual({search["id"] for search in home.active_searches()}, self.expected_home)

    def test_owner_revisions_archives_and_preexisting_disables_are_honoured(self):
        with self.conn as conn:
            conn.execute("UPDATE search_dashboard SET paused=1,revision=revision+1 WHERE query_id=41")
            conn.execute("UPDATE search_dashboard SET revision=revision+1 WHERE query_id=51")
            conn.execute("INSERT INTO search_platforms(query_id,vinted_enabled) VALUES(51,0)")
            conn.execute("UPDATE search_dashboard SET archived=1 WHERE query_id=52")
        self.assertEqual(self.home_ids(), self.expected_home - {41, 51, 52})
        self.assertTrue(scope.get_search(41)["paused"])
        self.assertFalse(scope.get_search(51)["vinted_enabled"])
        self.assertTrue(scope.get_search(52)["archived"])
        for key in (176, 177, 178):
            self.assertNotIn(key, scope.selection())
            self.assertNotIn(key, self.home_ids())
        self.assertIsNone(scope.get_search(999))

    def test_override_copies_readonly_input_and_requires_recorded_flags(self):
        raw = search_settings.get_search(41)
        original = dict(raw)
        adjusted = scope.for_home(MappingProxyType(raw), selected=scope.selection())
        self.assertIsInstance(adjusted, dict)
        self.assertEqual((adjusted["paused"], adjusted["vinted_enabled"]), (0, 1))
        self.assertEqual(raw, original)
        self.assertEqual(adjusted["reference_id"], raw["reference_id"])
        self.assertEqual(adjusted["vinted_max_total"], raw["vinted_max_total"])
        for changed in (dict(raw, paused=1), dict(raw, revision=0), dict(raw, archived=1)):
            self.assertIs(scope.for_home(changed, selected=scope.selection()), changed)
        self.assertIs(scope.for_home(raw, selected={}), raw)
        self.assertIsNone(scope.for_home(None))

    def test_missing_or_malformed_marker_does_not_restore_any_guide(self):
        for marker in (None, "not JSON", "[]", '{"changed":[[41,0,1],[41,0,1]]}',
                       '{"changed":[[41,true,1]]}'):
            with self.subTest(marker=marker), self.conn as conn:
                conn.execute("DELETE FROM parameters WHERE key=?", (original_search_selection.MARKER,))
                if marker is not None:
                    conn.execute("INSERT INTO parameters(key,value) VALUES(?,?)",
                                 (original_search_selection.MARKER, marker))
            self.assertEqual(scope.selection(), {})
            self.assertEqual(self.home_ids(), set(range(1, 41)) | {175})

    def test_notify_and_delivery_keep_home_guide_but_saved_delivery_is_rejected(self):
        row = self.queue_home()
        self.delivery_context()
        details = self.details()
        self.assertIn("Your resale target", details["guide"])
        self.assertEqual(details["budget"]["max_total"], 1500)
        self.assertTrue(vinted_alerts.prepare_listing(row, details))
        self.assertEqual(self.outbox()["query_id"], 41)
        self.assertEqual(self.outbox()["reference_id"], "pic")
        self.assertNotEqual(self.details()["home_discovery"]["reason"], "recommendation")
        details.pop("home_discovery")
        with self.conn as conn:
            conn.execute("UPDATE vinted_alert_details SET payload=? WHERE item_id='500'", (json.dumps(details),))
            conn.execute("UPDATE alert_outbox SET content='Saved search' WHERE item_id='500'")
        self.assertFalse(vinted_alerts.prepare_listing(row, details))
        self.assertEqual(self.outbox()["status"], "cancelled")
        self.assertEqual(self.outbox()["error"], "Search no longer active for Vinted")

    def test_owner_edit_after_queue_removes_home_guidance_before_delivery(self):
        row = self.queue_home()
        self.delivery_context()
        with self.conn as conn:
            conn.execute("UPDATE search_dashboard SET revision=revision+1 WHERE query_id=41")
        self.assertTrue(vinted_alerts.prepare_listing(row))
        self.assertIsNone(self.outbox()["query_id"])
        self.assertIsNone(self.outbox()["reference_id"])
        self.assertEqual(self.details()["home_discovery"]["reason"], "recommendation")
        self.assertEqual(self.details()["guide"], "")

    def test_purchase_limits_require_stored_home_origin_and_current_owner_rules(self):
        row = self.queue_home()
        with patch.object(vinted_budget, "tap_shipping_maximum", return_value=None):
            self.assertEqual(vinted_budget.purchase_limits(row).total_maximum, 1500)
            for untrusted in (dict(row, item_id="missing"), dict(row, query_id=51)):
                with self.assertRaises(BuyerError) as raised:
                    vinted_budget.purchase_limits(untrusted)
                self.assertEqual(raised.exception.reason, "search_inactive")
            stored = self.details()
            saved = dict(stored)
            saved.pop("home_discovery")
            with self.conn as conn:
                conn.execute("UPDATE vinted_alert_details SET payload=? WHERE item_id='500'", (json.dumps(saved),))
            with self.assertRaises(BuyerError) as raised:
                vinted_budget.purchase_limits(row)
            self.assertEqual(raised.exception.reason, "search_inactive")
            with self.conn as conn:
                conn.execute("UPDATE vinted_alert_details SET payload=? WHERE item_id='500'", (json.dumps(stored),))
                conn.execute("UPDATE search_dashboard SET revision=revision+1 WHERE query_id=41")
            with self.assertRaises(BuyerError) as raised:
                vinted_budget.purchase_limits(row)
            self.assertEqual(raised.exception.reason, "search_inactive")


if __name__ == "__main__":
    unittest.main()
