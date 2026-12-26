"""Offline, atomic paused-cohort imports against real SQLite and Flask."""

import copy
import json
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from test_search_controls import DatabaseFixture
from werkzeug.security import generate_password_hash

import db
import search_draft_import as drafts
import search_settings
import vinted_keywords
from home_search_scope import active_searches as home_searches
from search_proxy_routes import Route, SearchProxyRoutes
from web_ui_plugin.web_ui import create_app


class DraftImportTests(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        with closing(search_settings.connection()) as conn, conn:
            conn.executemany("INSERT INTO search_dashboard(query_id,paused) VALUES(?,1)",
                             [(i,) for i in range(41, 45)])
            conn.executemany("INSERT INTO parameters(key,value) VALUES(?,?)", [
                ("vinted_fixed_search_assignments_v1", json.dumps({"one": list(range(1,21)), "two": list(range(21,41))})),
                ("vinted_fixed_search_route_holds_v1", '{"one":2000000000,"two":2000000001}'),
            ])
        self.manifest = dict(schema_version=1, batch_id="offline-reviewed-drafts-v1",
                             folder_name="100 reviewed drafts", expected_active_scheduler_ids=list(range(1,41)),
                             entries=[self.entry(i) for i in range(1,101)])

    @staticmethod
    def entry(rank):
        return dict(rank=rank, name=f"Brand {rank} fur hood", keyword="fur hood",
                    filter_url=f"https://www.vinted.co.uk/catalog?brand_ids[]={rank}&catalog[]=1037&size_ids[]=2&size_ids[]=3&status_ids[]=2",
                    max_total_pence=2500, exclusions=["teddy", "missing fur", "damaged zip"],
                    notes="Look for a complete hood trim. Provisional resale target £40–£50.")

    def raw(self, manifest=None):
        return json.dumps(self.manifest if manifest is None else manifest)

    def count(self, table):
        with closing(sqlite3.connect(db.DB_PATH)) as conn:
            return conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]

    def snapshot(self):
        with closing(sqlite3.connect(db.DB_PATH)) as conn:
            tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
            return {table: conn.execute(f'SELECT * FROM "{table}"').fetchall() for table in tables}

    def test_one_hundred_paused_rows_preserve_all_existing_data_and_live_routes(self):
        before = self.snapshot()
        active_before = vinted_keywords.expand(search_settings.active_queries())
        home_before = [r["id"] for r in home_searches()]
        routes = SearchProxyRoutes((Route("one", "http://a:1", tuple(range(1,21))),
                                    Route("two", "http://b:2", tuple(range(21,41)))),
                                   catalogue_factory=lambda **_: object())
        routes.validate_active(active_before)
        result = drafts.apply(self.raw())
        self.assertFalse(result["replayed"])
        self.assertEqual(result["created"], 100)
        self.assertEqual(result["paused"], 100)
        self.assertEqual(len(result["query_ids"]), 100)
        active_after = vinted_keywords.expand(search_settings.active_queries())
        self.assertEqual(active_after, active_before)
        routes.validate_active(active_after)
        self.assertEqual([r["id"] for r in home_searches()], home_before)
        after = self.snapshot()
        writable = {"queries", "search_dashboard", "search_preferences", "search_buying_guide",
                    "vinted_search_budgets", "search_platforms", "vinted_keyword_variants", "search_folders"}
        for table, rows in before.items():
            with self.subTest(table=table):
                if table in writable:
                    self.assertTrue(all(row in after[table] for row in rows))
                else:
                    self.assertEqual(after[table], rows)
        for rank, query_id in enumerate(result["query_ids"], 1):
            row = search_settings.get_search(query_id)
            self.assertEqual((row["paused"], row["archived"], row["rebaseline"]), (1,0,1))
            self.assertEqual((row["vinted_enabled"], row["ebay_enabled"]), (1,0))
            self.assertEqual(row["query_name"], f"{rank:03d} · Brand {rank} fur hood")
            self.assertEqual(row["shared_keywords"], ["fur hood"])
            self.assertEqual(row["vinted_keywords"], ["fur hood"])
            self.assertEqual(row["vinted_max_total"], 2500)
            self.assertEqual(row["vinted_postage_estimate"], 220)
            self.assertNotIn("search_text", row["query"])
            self.assertEqual(len(row["vinted_variants"]), 1)
            self.assertFalse(row["vinted_variants"][0]["primed"])
        with closing(sqlite3.connect(result["backup"])) as backup:
            self.assertEqual(backup.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(backup.execute("SELECT COUNT(*) FROM queries").fetchone()[0], 44)

    def test_repeat_is_idempotent_and_never_overwrites_later_user_edits(self):
        result = drafts.apply(self.raw())
        query_id = result["query_ids"][0]
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.execute("UPDATE queries SET query_name='Owner edited this draft' WHERE id=?", (query_id,))
        with patch.object(drafts, "_backup") as backup:
            replay = drafts.apply(self.raw())
        backup.assert_not_called()
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["query_ids"], result["query_ids"])
        self.assertEqual(self.count("queries"), 144)
        self.assertEqual(search_settings.get_search(query_id)["query_name"], "Owner edited this draft")
        self.manifest["entries"][0]["notes"] = "A changed draft"
        with self.assertRaisesRegex(ValueError, "already used"):
            drafts.apply(self.raw())
        self.assertEqual(self.count("queries"), 144)

    def test_invalid_last_row_cannot_create_partial_batch(self):
        cases = [
            ("keyword", "fur, hood"), ("keyword", "fur\nhood"),
            ("keyword", "fur;hood"), ("keyword", "  "),
            ("max_total_pence", 220), ("max_total_pence", True),
            ("filter_url", "https://other.example/catalog?brand_ids[]=1&catalog[]=2"),
            ("filter_url", "https://www.vinted.co.uk/catalog?brand_ids[]=1&catalog[]=2&unsupported=x"),
            ("filter_url", "https://www.vinted.co.uk/catalog?brand_ids[]=bad&catalog[]=2"),
            ("filter_url", "https://www.vinted.co.uk/catalog?brand_ids[]=1&catalog[]=2&price_from=0"),
            ("filter_url", "https://www.vinted.co.uk/catalog?brand_ids[]=1&catalog[]=2&price_from=5.00"),
            ("exclusions", ["fur"]), ("exclusions", ["teddy", "TEDDY"]),
            ("exclusions", ["a"] * 61), ("reference_source_id", -1),
        ]
        before = self.snapshot()
        for key, value in cases:
            with self.subTest(field=key, value=value):
                manifest = copy.deepcopy(self.manifest)
                manifest["entries"][-1][key] = value
                with self.assertRaises(ValueError):
                    drafts.apply(self.raw(manifest))
                self.assertEqual(self.snapshot(), before)

    def test_database_failure_halfway_rolls_back_entire_cohort_and_marker(self):
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.execute("""CREATE TRIGGER fail_mid_import BEFORE INSERT ON queries
                WHEN NEW.query_name LIKE '051 %' BEGIN SELECT RAISE(ABORT,'offline failure'); END""")
        before = self.snapshot()
        with self.assertRaises(sqlite3.IntegrityError):
            drafts.apply(self.raw())
        self.assertEqual(self.snapshot(), before)
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.execute("DROP TRIGGER fail_mid_import")
        self.assertEqual(drafts.apply(self.raw())["created"], 100)

    def test_canonical_alias_duplicates_rejected_but_existing_search_overlap_allowed(self):
        self.manifest["entries"][1]["filter_url"] = (
            "https://www.vinted.co.uk/catalog?attribute_ids[brand]=1&attribute_ids[catalog]=1037"
            "&attribute_ids[size]=3,2&attribute_ids[status]=2")
        self.manifest["entries"][1]["max_total_pence"] = 3500
        with self.assertRaisesRegex(ValueError, "Duplicate effective"):
            drafts.apply(self.raw())
        self.manifest["entries"][1] = self.entry(2)
        prepared, _ = drafts.prepare(self.raw())
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE queries SET query=? WHERE id=1", (prepared["entries"][0]["effective_url"],))
        self.assertEqual(drafts.apply(self.raw())["created"], 100)

    def test_expected_ids_include_keyword_expansion_and_exclude_home_only_guides(self):
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE search_dashboard SET paused=0 WHERE query_id=41")
            conn.execute("INSERT INTO vinted_home_guides VALUES(41,'offline_home_style')")
            vinted_keywords.save(conn, 1, "https://www.vinted.co.uk/catalog?brand_ids[]=1", ["fur hood"])
        self.manifest["expected_active_scheduler_ids"] = sorted(vinted_keywords.expand(search_settings.active_queries()))
        self.assertEqual(len(self.manifest["expected_active_scheduler_ids"]), 40)
        self.assertNotIn(41, self.manifest["expected_active_scheduler_ids"])
        self.assertLess(self.manifest["expected_active_scheduler_ids"][0], 0)
        self.assertEqual(drafts.apply(self.raw())["created"], 100)

    def test_assignment_or_folder_conflict_rejects_without_mutating_existing_rows(self):
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.execute("UPDATE search_dashboard SET paused=0 WHERE query_id=41")
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "active search assignment changed"):
            drafts.apply(self.raw())
        self.assertEqual(self.snapshot(), before)
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.execute("UPDATE search_dashboard SET paused=1 WHERE query_id=41")
            conn.execute("INSERT INTO search_folders(name) VALUES(?)", (self.manifest["folder_name"],))
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, "existing folder"):
            drafts.apply(self.raw())
        self.assertEqual(self.snapshot(), before)

    def test_shared_photo_references_preserve_order_and_image_bytes(self):
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.executemany("INSERT INTO dashboard_media(id,image,created) VALUES(?,?,0)",
                             [("collage", b"original collage"), ("first", b"photo one"), ("second", b"photo two")])
            conn.execute("UPDATE search_dashboard SET reference_id='collage' WHERE query_id=41")
            conn.executemany("INSERT INTO search_reference_photos VALUES(41,?,?)", [(0,"second"),(1,"first")])
        self.manifest["entries"][0]["reference_source_id"] = 41
        before = self.snapshot()
        result = drafts.apply(self.raw())
        with closing(sqlite3.connect(db.DB_PATH)) as conn:
            photos = conn.execute("SELECT position,media_id FROM search_reference_photos WHERE query_id=? ORDER BY position", (result["query_ids"][0],)).fetchall()
        self.assertEqual(photos, [(0,"second"),(1,"first")])
        self.assertEqual(search_settings.get_search(result["query_ids"][0])["reference_id"], "collage")
        self.assertEqual(self.snapshot()["dashboard_media"], before["dashboard_media"])
        self.assertEqual(search_settings.get_search(41)["reference_id"], "collage")

    def test_invalid_or_future_reference_source_rolls_back_all_rows(self):
        for source in (44, 45, 999999):
            with self.subTest(source=source):
                self.manifest["entries"][-1]["reference_source_id"] = source
                before = self.snapshot()
                with self.assertRaisesRegex(ValueError, "no saved comparison"):
                    drafts.apply(self.raw())
                self.assertEqual(self.snapshot(), before)

    def test_authenticated_csrf_form_accepts_large_collection_and_never_starts_searches(self):
        app = create_app({"TESTING": True, "SESSION_COOKIE_SECURE": False})
        client = app.test_client()
        path = "/search-review/drafts"
        self.assertEqual(client.get(path).location, "/login")
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("UPDATE dashboard_auth SET password_hash=?", (generate_password_hash("offline password"),))
        with client.session_transaction() as session:
            session["owner"] = True
            session["csrf"] = "offline-csrf"
        self.assertEqual(client.get(path).status_code, 200)
        self.assertEqual(client.post(path, data={"manifest": self.raw()}).status_code, 400)
        self.assertEqual(self.count("queries"), 44)
        for row in self.manifest["entries"]:
            row["notes"] = "Reviewed buying note and resale evidence. " * 19
            row["exclusions"] = [f"unwanted style {i}" for i in range(35)]
        self.assertGreater(len(self.raw()), 100_000)
        response = client.post(path, data={"csrf":"offline-csrf", "manifest":self.raw()})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True)[:200])
        self.assertIn(b"100 paused searches saved", response.data)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(len(search_settings.active_queries()), 40)
        replay = client.post(path, data={"csrf":"offline-csrf", "manifest":self.raw()})
        self.assertEqual(replay.status_code, 200)
        self.assertIn(b"already imported as 100 paused searches", replay.data)
        self.assertIn(b"Your later edits are preserved", replay.data)
        self.assertNotIn(b"Your current 40 live searches are unchanged", replay.data)
        self.assertEqual(self.count("queries"), 144)
        self.assertEqual(client.post(path, data={"csrf":"offline-csrf", "manifest":"x" * 400001}).status_code, 409)


if __name__ == "__main__":
    unittest.main()
