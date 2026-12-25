"""Read-only seller Home hints using an isolated offline SQLite database."""

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import db
from saved_search_home import HomeHints
from saved_search_rules import compile_rule


def card(number, seen, **changes):
    return dict({
        "id": str(number), "first_seen_at": seen,
        "url": f"https://www.vinted.co.uk/items/{number}-jacket",
        "title": "Fur trim jacket", "brand": "River Island",
        "size": "UK 10", "price": "7.50",
    }, **changes)


class HomeHintTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "snapshot #1.sqlite3"
        self.enterContext(patch.object(db, "DB_PATH", str(self.path)))
        self.conn = self.enterContext(closing(sqlite3.connect(self.path, isolation_level=None)))
        self.conn.executescript("""
            CREATE TABLE parameters(key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO parameters VALUES('home_monitor_enabled','1');
            CREATE TABLE finder_listing_accounts(role TEXT PRIMARY KEY, blocked_at REAL, resumed_at REAL);
            INSERT INTO finder_listing_accounts VALUES('seller',NULL,0),('buyer',NULL,0);
            CREATE TABLE vinted_home_pages(role TEXT PRIMARY KEY, fetched_at REAL, cards TEXT);
            CREATE TABLE alert_outbox(item_id TEXT PRIMARY KEY, platform TEXT, status TEXT);
        """)
        self.reader = HomeHints()

    def save(self, at, cards, role="seller"):
        self.conn.execute("INSERT OR REPLACE INTO vinted_home_pages VALUES(?,?,?)",
                          (role, at, json.dumps(cards)))

    def baseline(self):
        self.save(100, [card(10, 100)])
        self.assertEqual(self.reader.read(100), [])

    def test_only_new_seller_cards_are_hints_without_database_changes(self):
        self.baseline()
        self.save(101, [card(99, 101)], "buyer")
        self.save(101, [card(11, 101), card(10, 100), card(11, 101)])
        before = list(self.conn.iterdump())
        sample, = self.reader.read(101)
        self.assertEqual((sample.id, sample.price, sample.label), (11, 750, "river island"))
        rule = compile_rule("https://www.vinted.co.uk/catalog?search_text=fur+trim&price_to=8")
        self.assertGreater(rule.score(sample, {}), 0)
        self.assertEqual(self.reader.read(102), [])
        self.assertEqual(before, list(self.conn.iterdump()))
        self.save(103, [])
        self.reader.read(103)
        self.save(104, [card(11, 104)])
        self.assertEqual(self.reader.read(104), [])

    def test_stale_future_invalid_and_already_queued_items_are_skipped(self):
        self.baseline()
        self.conn.executemany("INSERT INTO alert_outbox VALUES(?,'vinted',?)",
                              [("21", "sent"), ("22", "pending")])
        self.save(101, [card(23, 101)])
        self.assertEqual(self.reader.read(150), [])
        self.save(153, [card(11, 153)])
        self.assertEqual(self.reader.read(151), [])
        self.save(152, [
            card(12, 101), card(13, 200), card(14, 152, currency="EUR"),
            card(15, 152, url="https://other.example/items/15"),
            card(16, 152, url="https://www.vinted.co.uk/items/17"),
            card(17, 152, size="UK 16"), card(18, 152, price="nan"),
            card(19, 152, title=[]), None, {}, card(21, 152), card(22, 152), card(23, 152)
        ])
        self.assertEqual([c.id for c in self.reader.read(152)], [23])

    def test_paused_sources_and_reconnect_require_a_new_baseline(self):
        self.baseline()
        for start, key, paused, on in (
            (101, "home_monitor_enabled", "0", "1"),
            (104, "saved_search_alerts_paused", "1", "0"),
        ):
            self.conn.execute("INSERT OR REPLACE INTO parameters VALUES(?,?)", (key, paused))
            self.save(start, [card(start, start)])
            self.assertEqual(self.reader.read(start), [])
            self.conn.execute("UPDATE parameters SET value=? WHERE key=?", (on, key))
            self.conn.execute("INSERT INTO parameters VALUES(?,?)", (key + "_changed_at", start + 1))
            self.save(start + 1, [card(start + 1, start + 1)])
            self.assertEqual(self.reader.read(start + 1), [])
            self.save(start + 2, [card(start + 2, start + 2)])
            self.assertEqual(self.reader.read(start + 2)[0].id, start + 2)
        self.conn.execute("UPDATE finder_listing_accounts SET blocked_at=107 WHERE role='seller'")
        self.save(108, [card(108, 108)])
        self.assertEqual(self.reader.read(108), [])
        self.conn.execute("UPDATE finder_listing_accounts SET blocked_at=NULL,resumed_at=109")
        self.assertEqual(self.reader.read(109), [])
        self.save(110, [card(110, 110)])
        self.assertEqual(self.reader.read(110), [])
        self.save(111, [card(111, 111), card(108, 108)])
        self.assertEqual([c.id for c in self.reader.read(111)], [111])

    def test_busy_database_skips_read_then_recovers_and_missing_file_stays_missing(self):
        self.baseline()
        self.save(101, [card(11, 101)])
        self.conn.execute("BEGIN EXCLUSIVE")
        with patch("saved_search_home.sqlite3.connect", wraps=sqlite3.connect) as connect:
            self.assertEqual(self.reader.read(101), [])
            self.assertEqual(connect.call_args.kwargs["timeout"], 0)
            self.assertIn("mode=ro", connect.call_args.args[0])
        self.conn.rollback()
        self.assertEqual(self.reader.read(102)[0].id, 11)
        missing = self.path.with_name("missing.db")
        with patch.object(db, "DB_PATH", str(missing)):
            self.assertEqual(self.reader.read(103), [])
            self.assertFalse(missing.exists())

    def test_corrupt_oversized_and_unsupported_sources_fail_closed(self):
        self.baseline()
        for payload in ("broken", "{}", json.dumps([card(22, 101)] * 97), " " * 600000):
            self.conn.execute("UPDATE vinted_home_pages SET cards=?, fetched_at=101", (payload,))
            self.assertEqual(self.reader.read(101), [])
        self.conn.execute("DROP TABLE vinted_home_pages")
        self.assertEqual(self.reader.read(101), [])
