"""The October rebuild edits only its listed searches and keeps proxy routes."""

import json
import os
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from test_search_draft_import import DraftImportTests

import db
import home_search_scope
import october_search_rebuild as rebuild
import search_draft_import
import search_settings
import vinted_keywords
from october_search_report import START
from search_cohort_activation import COMMIT_KEY

BASE = "https://www.vinted.co.uk/catalog?order=newest_first&currency=GBP&brand_ids[]=77&catalog[]=1037&size_ids[]=2"


class RebuildTests(unittest.TestCase):
    def setUp(self):
        fixture = self.fixture = DraftImportTests(
            "test_one_hundred_paused_rows_preserve_all_existing_data_and_live_routes")
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.ids = search_draft_import.apply(fixture.raw())["query_ids"]
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.execute("INSERT INTO search_dashboard(query_id,paused) SELECT id,1 FROM queries WHERE id<=40 ON CONFLICT DO UPDATE SET paused=1")
            conn.executemany("UPDATE search_dashboard SET paused=0,rebaseline=0 WHERE query_id=?", [(i,) for i in self.ids])
            conn.execute("UPDATE queries SET last_item=5 WHERE id=?", (self.ids[0],))
            conn.execute("UPDATE vinted_keyword_variants SET primed=1,max_item_id=99,last_item=5")
            conn.execute("INSERT INTO parameters VALUES(?,?)", (COMMIT_KEY, json.dumps({"plan": {"new_ids": self.ids}})))
            conn.execute("INSERT INTO search_audit_runs(id,started_at,manifest_sha) VALUES('r',1,'x')")
        self.log(1, dict(query=BASE + "&price_to=30&search_text=fur", exclusions=[], vinted_max_total=None))
        self.log(2, dict(query=BASE + "&price_to=15.00", exclusions=["christmas"], vinted_max_total=1500,
                         shared_keywords=["cable knit", "babydoll"]))
        self.plan = [[self.ids[0], 1, "fur", "Brand — fur coats"], [self.ids[1], 2, "cable knit", "Brand — knitwear"]]

    def log(self, query_id, rules):
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.execute("""INSERT INTO alert_outbox(item_id,query_id,search_name,content,url,title,price,currency,found_at,status)
                VALUES(?,?,'old','x','https://example.test','t','5','GBP',1,'sent')""", (f"i{query_id}", query_id))
            conn.execute("INSERT INTO search_match_log VALUES('r',?,?,1,'old',?,1,?,'{}')",
                         (f"i{query_id}", query_id, START + 10, json.dumps(rules)))

    def variants(self):
        with closing(sqlite3.connect(db.DB_PATH)) as conn:
            return dict(conn.execute("SELECT query_id,id FROM vinted_keyword_variants"))

    def backups(self):
        return len(list((Path(db.DB_PATH).parent / "backups").glob("*")))

    def test_listed_searches_take_october_rules_and_everything_else_is_unchanged(self):
        variants, backups = self.variants(), self.backups()
        active = sorted(vinted_keywords.expand(search_settings.active_queries()))
        home, before = [r["id"] for r in home_search_scope.active_searches()], self.fixture.snapshot()
        others = [search_settings.get_search(i) for i in self.ids[2:]]
        self.assertEqual(rebuild.apply_once(json.dumps(self.plan)), {"rebuilt": 2, "active": 100})
        self.assertEqual(self.variants(), variants)
        self.assertEqual(sorted(vinted_keywords.expand(search_settings.active_queries())), active)
        self.assertEqual([r["id"] for r in home_search_scope.active_searches()], home)
        self.assertEqual([search_settings.get_search(i) for i in self.ids[2:]], others)
        fur, knit = (search_settings.get_search(i) for i in self.ids[:2])
        self.assertIn("price_to=30", fur["query"])
        self.assertIn("search_text=fur", fur["vinted_variants"][0]["url"])
        self.assertIsNone(fur["vinted_max_total"])
        self.assertEqual(fur["shared_keywords"], [])  # October did not require the word in the text.
        self.assertEqual(fur["query_name"], "001 · Brand — fur coats")
        self.assertEqual((knit["vinted_max_total"], knit["shared_keywords"], knit["exclusions"]),
                         (1500, ["cable knit"], ["christmas"]))
        for search in (fur, knit):
            self.assertTrue(search["rebaseline"])
            self.assertIsNone(search["last_item"])
            row = search["vinted_variants"][0]
            self.assertEqual((row["primed"], row["max_item_id"], row["last_item"]), (0, 0, None))
        after = self.fixture.snapshot()
        touched = {"queries", "search_dashboard", "search_preferences", "vinted_search_budgets",
                   "search_platforms", "vinted_keyword_variants", "parameters", "sqlite_sequence"}
        self.assertEqual({t for t in before if before[t] != after[t]} - touched, set())
        self.assertEqual(self.backups(), backups + 1)

    def test_repeat_never_overwrites_a_later_owner_edit(self):
        rebuild.apply_once(json.dumps(self.plan))
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.execute("UPDATE queries SET query_name='Mine' WHERE id=?", (self.ids[0],))
        before = self.fixture.snapshot()
        self.assertIsNone(rebuild.apply_once(json.dumps(self.plan)))
        self.assertEqual(self.fixture.snapshot(), before)

    def test_bad_plans_change_nothing_and_do_not_stop_startup(self):
        slot = self.ids[0]
        bad = [[[slot, 1, "coat", "x"]], [[slot, 3, "fur", "x"]], [[1, 1, "fur", "x"]],
               [[slot, 2, "henley", "x"]], [self.plan[0], self.plan[0]],
               [self.plan[0], [self.ids[1], 1, "fur", "same search twice"]], "not a list"]
        before, backups = self.fixture.snapshot(), self.backups()
        for plan in bad:
            with self.subTest(plan=plan), patch.dict(os.environ, {rebuild.SETTING: json.dumps(plan)}):
                with self.assertLogs(rebuild.logger, "WARNING"):
                    self.assertIsNone(rebuild.startup())
                self.assertEqual(self.fixture.snapshot(), before)
        self.assertEqual(self.backups(), backups + 1)  # Only the duplicate gets past the first checks.
        with patch.dict(os.environ, {rebuild.SETTING: ""}):
            self.assertIsNone(rebuild.startup())

    def test_reword_changes_only_the_word_and_restarts_quietly(self):
        rebuild.apply_once(json.dumps(self.plan))
        slot, variants = self.ids[1], self.variants()
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.execute("UPDATE vinted_keyword_variants SET primed=1,max_item_id=99")
        old, other = search_settings.get_search(slot), search_settings.get_search(self.ids[0])
        before = self.fixture.snapshot()
        for bad in ([[slot, "coat", "wrap", "x"]], [[slot, "cable knit", "christmas", "x"]], [[1, "a", "b", "x"]], [[slot]]):
            with self.subTest(bad=bad), patch.dict(os.environ, {rebuild.REWORD_SETTING: json.dumps(bad)}):
                with self.assertLogs(rebuild.logger, "WARNING"):
                    rebuild.startup()
                self.assertEqual(self.fixture.snapshot(), before)
        plan = json.dumps([[slot, "cable knit", "wrap", "Brand — wrap knitwear"]])
        self.assertEqual(rebuild.reword_once(plan), {"reworded": 1, "active": 100})
        new = search_settings.get_search(slot)
        self.assertEqual((new["shared_keywords"], new["vinted_keywords"]), (["wrap"], ["wrap"]))
        self.assertIn("search_text=wrap", new["vinted_variants"][0]["url"])
        self.assertEqual((new["vinted_variants"][0]["primed"], new["query_name"]), (0, "002 · Brand — wrap knitwear"))
        for key in ("query", "exclusions", "vinted_max_total", "reference_id", "reminder"):
            self.assertEqual(new[key], old[key])
        self.assertEqual(search_settings.get_search(self.ids[0]), other)
        self.assertEqual(self.variants(), variants)
        self.assertIsNone(rebuild.reword_once(plan))

    def test_swap_copies_sizes_and_blocked_words_and_photos_only_within_a_brand(self):
        rebuild.apply_once(json.dumps(self.plan))
        source, same, other = self.ids[1], self.ids[2], self.ids[3]
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            media = "photo"
            conn.execute("INSERT INTO dashboard_media VALUES('photo','image/jpeg',X'00',1)")
            conn.execute("DELETE FROM search_reference_photos WHERE query_id=?", (source,))
            conn.execute("INSERT INTO search_reference_photos(query_id,position,media_id) VALUES(?,0,?)", (source, media))
        variants, before = self.variants(), self.fixture.snapshot()
        untouched = [search_settings.get_search(i) for i in self.ids if i not in (same, other)]
        good = [[same, source, [77], 12, 15, "lace", "Brand — lace tops"],
                [other, source, [5, 6], 13, 20, "wrap", "Another — wraps"]]
        for bad in ([[same, source, [77], 12, 15, "christmas", "x"]], [[1, source, [77], 12, 15, "lace", "x"]],
                    [good[0], [other, same, [5], 13, 20, "wrap", "x"]], [[same, source, [], 12, 15, "lace", "x"]],
                    [good[0], [other, *good[0][1:]]], [[same, source, ["77"], 12, 15, "lace", "x"]]):
            with self.subTest(bad=bad), patch.dict(os.environ, {rebuild.SWAP_SETTING: json.dumps(bad)}):
                with self.assertLogs(rebuild.logger, "WARNING"):
                    rebuild.startup()
                self.assertEqual(self.fixture.snapshot(), before)
        self.assertEqual(rebuild.swap_once(json.dumps(good)), {"swapped": 2, "active": 100})
        first, second = search_settings.get_search(same), search_settings.get_search(other)
        self.assertEqual((first["shared_keywords"], first["exclusions"], first["vinted_max_total"], first["query_name"]),
                         (["lace"], ["christmas"], None, "003 · Brand — lace tops"))
        for part in ("brand_ids%5B%5D=5&brand_ids%5B%5D=6", "catalog%5B%5D=13", "size_ids%5B%5D=2", "price_to=20"):
            self.assertIn(part, second["query"])
        self.assertIn("search_text=wrap", second["vinted_variants"][0]["url"])
        self.assertEqual((first["vinted_variants"][0]["primed"], first["rebaseline"]), (0, True))
        with closing(sqlite3.connect(db.DB_PATH)) as conn:
            photos = [conn.execute("SELECT COUNT(*) FROM search_reference_photos WHERE query_id=?", (q,)).fetchone()[0]
                      for q in (same, other)]
        self.assertEqual(photos, [1, 0])
        self.assertEqual([search_settings.get_search(i) for i in self.ids if i not in (same, other)], untouched)
        self.assertEqual(self.variants(), variants)
        self.assertIsNone(rebuild.swap_once(json.dumps(good)))
        later = json.dumps([[same, source, [77], 13, 18, "zip", "Brand — zip knitwear"]])
        self.assertEqual(rebuild.swap_once(later), {"swapped": 1, "active": 100})
        done = self.fixture.snapshot()
        for plan in (later, json.dumps(good)):  # Neither plan can undo a newer change.
            self.assertIsNone(rebuild.swap_once(plan))
        self.assertEqual(self.fixture.snapshot(), done)
        self.assertEqual(self.variants(), variants)

    def test_added_blocked_words_leave_womens_listings_alone(self):
        for title in ("Women's fur coat", "Womens fur coat", "Ladies jacket"):
            self.assertIsNone(search_settings.excluded_by(title, rebuild.BLOCKED) or None)
        self.assertTrue(search_settings.excluded_by("Mens fur coat", rebuild.BLOCKED))


if __name__ == "__main__":
    unittest.main()
