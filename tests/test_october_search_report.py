"""The October report is opt-in, read-only and free of private definitions."""

import json
import os
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from test_search_controls import DatabaseFixture

import db
import october_search_report as october
import search_settings


class OctoberReportTests(DatabaseFixture, unittest.TestCase):
    def alert(self, conn, item, query_id, sent_at, content="Alert"):
        conn.execute(
            """INSERT INTO alert_outbox(item_id,query_id,search_name,content,url,title,
            price,currency,found_at,status,sent_at) VALUES(?,?,'private name',?,
            'https://private.invalid','private title','1','GBP',?,'sent',?)""",
            (item, query_id, content, sent_at, sent_at),
        )

    def setUp(self):
        super().setUp()
        current = search_settings.get_search(1)
        rules = {key: current.get(key) for key in october.COMPARED}
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            inside = october.START + 60
            self.alert(conn, "a", 1, october.START)
            self.alert(conn, "b", 1, october.END - 1)
            self.alert(conn, "c", 2, inside)
            self.alert(conn, "early", 3, october.START - 1)
            self.alert(conn, "late", 3, october.END)
            self.alert(conn, "home", 4, inside, "🏠 Home alert")
            conn.execute("INSERT INTO search_audit_runs VALUES('run',1,1,'sha','{}')")
            for item, query_id, value in (("a", 1, rules), ("c", 2, {**rules, "exclusions": "private words"})):
                conn.execute("INSERT INTO search_match_log VALUES('run',?,?,0,'old',?,1,?,'{}')",
                             (item, query_id, inside, json.dumps(value)))

    def test_counts_only_saved_search_alerts_in_the_exact_window(self):
        report = october.build()
        rows = {row[0]: row for row in report["rows"]}
        self.assertEqual(set(rows), {1, 2})
        self.assertEqual((rows[1][1], rows[2][1]), (2, 1))
        self.assertEqual(rows[1][4], [])
        self.assertIn("exclusions", rows[2][4])
        self.assertEqual(report["days"], {"2026-10-21": 2, "2026-10-24": 1})

    def test_disabled_by_default_and_logs_no_private_text_or_changes(self):
        def dump():
            with closing(sqlite3.connect(db.DB_PATH)) as conn:
                return list(conn.iterdump())
        before = dump()
        with patch.dict(os.environ, {october.SETTING: ""}):
            self.assertIsNone(october.emit())
        with patch.dict(os.environ, {october.SETTING: "1"}), self.assertLogs(october.logger) as logs:
            october.emit()
        self.assertNotIn("private", "".join(logs.output))
        self.assertEqual(dump(), before)

    def test_failure_never_stops_startup(self):
        with (patch.dict(os.environ, {october.SETTING: "1"}),
              patch.object(october, "build", side_effect=RuntimeError("private detail")),
              self.assertLogs(october.logger, "WARNING") as logs):
            self.assertIsNone(october.emit())
        self.assertNotIn("private detail", "".join(logs.output))

    def test_current_report_is_opt_in_read_only_and_has_no_listing_text(self):
        def dump():
            with closing(sqlite3.connect(db.DB_PATH)) as conn:
                return list(conn.iterdump())
        before = dump()
        with patch.dict(os.environ, {october.CURRENT_SETTING: ""}):
            self.assertIsNone(october.emit_current())
        with patch.dict(os.environ, {october.CURRENT_SETTING: "1"}), self.assertLogs(october.logger) as logs:
            rows = {row["id"]: row for row in october.emit_current()}
        self.assertEqual(len(rows), len(search_settings.active_queries()))
        self.assertEqual(rows[1]["alerts"], {"sent": 2})
        self.assertIn("search_text=test1", rows[1]["url"])
        self.assertNotIn("private", "".join(logs.output))
        self.assertEqual(dump(), before)

    def test_recent_alerts_and_price_count_only_since_the_last_swap(self):
        now = october.END + 86400
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            self.alert(conn, "new", 1, now - 60)
            conn.execute("UPDATE alert_outbox SET price='9.50' WHERE item_id='new'")
        rows = {row["id"]: row["recent"] for row in october.build_current(now)}
        self.assertEqual(rows[1], {"days": 7, "sent": 3, "price": 1.0})
        self.assertEqual(rows[4]["sent"], 0)
        with closing(sqlite3.connect(db.DB_PATH)) as conn, conn:
            conn.execute("INSERT INTO parameters VALUES('saved_search_swap_v1:x',?)",
                         (json.dumps({"applied_at": now - 86400 / 2, "plan": [[1, 2]]}),))
        rows = {row["id"]: row["recent"] for row in october.build_current(now)}
        self.assertEqual(rows[1], {"days": 0.5, "sent": 1, "price": 9.5})


if __name__ == "__main__":
    unittest.main()
