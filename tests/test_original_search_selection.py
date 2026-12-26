"""Exercise the one-time Vinted-only selection against the full SQLite schema."""
import os
import unittest
from contextlib import closing
from unittest.mock import patch

import original_search_selection as selection
import resource_controls
import search_settings
import vinted_keywords
from test_search_controls import DatabaseFixture


class OriginalSelectionTests(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(
            os.environ, MSJ_INDIVIDUAL_SEARCHES="1", MSJ_ORIGINAL_URL_SELECTION="40-50"
        ))
        self.conn = self.enterContext(closing(search_settings.connection()))
        with self.conn as c:
            c.execute("INSERT INTO dashboard_media VALUES('pic',X'11',NULL,0)")
            # A supplied visual guide alone is not a user upload.
            c.execute("INSERT INTO finder_buy_guides VALUES(1,'pic','guide','name',1)")
            c.execute("UPDATE queries SET query='https://www.vinted.co.uk/catalog?search_text=+' WHERE id=44")
            c.execute("INSERT INTO search_reference_photos VALUES(43,0,'pic')")
            c.execute("INSERT INTO search_dashboard(query_id,reference_id) VALUES(42,'pic')")
            c.execute("INSERT INTO search_platforms(query_id,ebay_enabled) VALUES(42,1)")
            c.execute("INSERT INTO search_platforms(query_id,ebay_enabled,vinted_enabled) VALUES(41,1,0)")
            c.execute("INSERT INTO vinted_home_guides VALUES(40,'home')")
            c.execute("INSERT INTO search_dashboard(query_id,paused) VALUES(39,1)")
            c.execute("INSERT INTO search_dashboard(query_id,archived) VALUES(38,1)")
            for key in range(45, 49):
                c.execute("INSERT INTO queries(id,query) VALUES(?,?)",
                          (key, f"https://www.vinted.co.uk/catalog?search_text=top+{key}"))
            c.execute("INSERT INTO queries(id,query) VALUES(49,'https://www.vinted.co.uk/catalog')")
            vinted_keywords.save(c, 49, "https://www.vinted.co.uk/catalog", ["single", "second"])
            for item, platform, content in (("a", "vinted", "saved"), ("b", "ebay", "saved"),
                                            ("c", "vinted", "🏠 home")):
                c.execute("""INSERT INTO alert_outbox(item_id,query_id,search_name,content,url,title,
                            price,currency,found_at,platform) VALUES(?,42,'example',?,'','','','',0,?)""",
                          (item, content, platform))
            for platform in ("vinted", "ebay"):
                c.execute("""INSERT INTO keyword_candidates VALUES(?,'a',42,0,2,'{}',0,0,'pending','')""",
                          (platform,))

    def live(self):
        return {q[0] for q in search_settings.active_queries()}

    def test_only_current_originals_remain_and_restart_respects_owner_edits(self):
        result = selection.apply_once()
        self.assertTrue(result["applied"])
        self.assertEqual(result["paused"], 4)
        self.assertEqual(result["dual"], 1)
        self.assertEqual(self.live(), set(range(1, 38)) | set(range(45, 49)))
        self.assertIn(40, {q[0] for q in search_settings.active_queries(include_home=True)})
        self.assertEqual(resource_controls.request_rate(), 0)
        self.assertEqual(resource_controls.summary()["target"], 1)
        self.assertEqual(dict(self.conn.execute("SELECT item_id,status FROM alert_outbox")),
                         {"a": "cancelled", "b": "pending", "c": "pending"})
        self.assertEqual(tuple(self.conn.execute(
            "SELECT vinted_enabled,ebay_enabled,ebay_generation FROM search_platforms WHERE query_id=42"
        ).fetchone()), (0, 1, 0))
        self.assertEqual(tuple(self.conn.execute(
            "SELECT revision,status FROM keyword_candidates WHERE platform='ebay'"
        ).fetchone()), (1, "pending"))
        self.assertEqual(len(vinted_keywords.rows(49)), 2)
        with self.conn as c:
            c.execute("UPDATE search_dashboard SET paused=0 WHERE query_id=43")
        resource_controls.save_rate("0", 3)
        self.assertIsNone(selection.apply_once())
        self.assertIn(43, self.live())
        self.assertEqual(resource_controls.summary()["target"], 3)

    def test_unexpected_count_or_missing_opt_in_changes_nothing(self):
        before = self.live()
        with patch.dict(os.environ, MSJ_ORIGINAL_URL_SELECTION=""):
            self.assertIsNone(selection.apply_once())
        with patch.dict(os.environ, MSJ_ORIGINAL_URL_SELECTION="45-50"):
            self.assertFalse(selection.apply_once()["applied"])
        self.assertEqual(self.live(), before)
        self.assertEqual(resource_controls.summary()["target"], 15)

    def test_failed_change_rolls_back_and_can_retry(self):
        before = self.live()
        original = selection._pause

        def fail(conn, row, now):
            original(conn, row, now)
            raise RuntimeError("aborted")

        with patch.object(selection, "_pause", fail), self.assertRaises(RuntimeError):
            selection.apply_once()
        self.assertEqual(self.live(), before)
        self.assertTrue(selection.apply_once()["applied"])
