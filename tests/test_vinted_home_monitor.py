"""Offline Home worker account, freshness and real outbox regression tests."""

import json
import multiprocessing
import os
import signal
import sqlite3
import time
import unittest
from contextlib import closing, nullcontext
from itertools import pairwise
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_search_controls import DatabaseFixture

import db
import search_settings
import vinted_home_monitor as home


def run_stalled_home(entered):
    def stall():
        entered.set()
        time.sleep(30)

    with patch.object(home, "Monitor") as factory, patch.object(home, "enabled", return_value=True), patch.object(
        home, "WORKER_STALL_SECONDS", 1
    ):
        factory.return_value.tick.side_effect = stall
        home.run()


@unittest.skipUnless(hasattr(signal, "SIGALRM"), "requires a POSIX timer")
class HomeWorkerTests(unittest.TestCase):
    def test_real_stalled_child_exits_and_supervisor_starts_exactly_one_replacement(self):
        from process_watchdog import ensure_running

        entered = multiprocessing.Event()
        stopped = multiprocessing.Process(target=run_stalled_home, args=(entered,))
        stopped.start()
        try:
            self.assertTrue(entered.wait(5))
            stopped.join(5)
            self.assertEqual(stopped.exitcode, -signal.SIGALRM)
            stop = multiprocessing.Event()
            replacement = ensure_running(stopped, stop.wait, name="vinted-home-monitor")
            try:
                self.assertTrue(replacement.is_alive())
                self.assertIs(ensure_running(replacement, stop.wait, name="vinted-home-monitor"), replacement)
            finally:
                stop.set()
                replacement.join(5)
            self.assertEqual(replacement.exitcode, 0)
        finally:
            if stopped.is_alive():
                stopped.kill()
                stopped.join(5)

    def test_idle_ticks_renew_timer_and_exceptions_do_not(self):
        with patch.object(home, "Monitor") as factory, patch.object(home, "enabled", return_value=False), patch.object(
            home.signal, "alarm"
        ) as alarm, patch.object(home.time, "sleep"):
            factory.return_value.tick.side_effect = [None, None, OSError(), SystemExit()]
            home.run()
        self.assertEqual([call.args[0] for call in alarm.call_args_list], [180, 180, 180, 0])


class HomeMonitorTests(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "INSERT INTO parameters(key,value) VALUES ('home_monitor_enabled','1')"
            )
        self.now = 1000.0
        self.item = {
            "id": "500",
            "title": "Fitted vintage top",
            "category_ids": ["1904", "4", "12"],
            "url": "https://www.vinted.co.uk/items/500-top",
            "price": {"amount": "5.00", "currency_code": "GBP"},
            "brand_title": "Test",
            "size_title": "S",
            "description": "Full original seller description",
            "description_complete": True,
            "photos": ["https://images1.vinted.net/t/01_123_photo/123.jpg"],
        }
        self.age = {"verified": True, "checked_at": self.now, "max_age_seconds": 60}
        self.search = search_settings.get_search(1)
        self.match = {"query_id": 1, "reason": "brand_style"}
        self.fetch = Mock(return_value=("page", self.now))
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.patches = [
            patch.object(home, "_account_ready", return_value=None),
            patch.object(home, "active_searches", return_value=[self.search]),
            patch.object(
                home,
                "parse_home",
                return_value={
                    "reason": "ok",
                    "authenticated": True,
                    "items": [self.item],
                },
            ),
            patch.object(
                home,
                "parse_listing",
                side_effect=lambda *args, **kwargs: {
                    "item": self.item,
                    "age": self.age,
                    "reason": "ok",
                },
            ),
            patch.object(home, "match_candidate", return_value=self.match),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def rows(self):
        with closing(search_settings.connection()) as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM alert_outbox")]

    @patch.dict(os.environ, MSJ_HOME_FAST="1")
    def test_home_handoff_covers_fetch_parse_and_next_detail_then_releases(self):
        import vinted_home_handoff as handoff
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.home_handoff = handoff.HomeHandoff(clock=lambda: self.now)
        self.addCleanup(self.worker.home_handoff.close)
        self.worker.verified_ids["seller"] = "111"
        def fetch(role, url):
            self.assertTrue(handoff.active("111"))
            return "page", self.now
        def parse(_):
            self.assertTrue(handoff.active("111"))
            return {"reason": "ok", "authenticated": True, "items": [self.item]}
        self.fetch.side_effect = fetch
        home.parse_home.side_effect = parse
        self.worker.tick()
        self.assertTrue(handoff.active("111"))
        self.assertEqual(self.worker.home_handoff.until, 1003)
        original = dict(self.worker.pending["seller"][0])
        self.now = 1001
        self.worker.tick()
        self.assertFalse(handoff.active("111"))
        self.assertEqual(self.fetch.call_count, 2)
        self.assertEqual(original["_home_first_seen_at"], 1000)
        self.assertEqual(original["_home_verify_until"], 1180)
        self.assertEqual([row["item_id"] for row in self.rows()], ["500"])

    @patch.dict(os.environ, MSJ_HOME_FAST="1")
    def test_home_handoff_closes_on_error_pause_account_change_and_idle_expiry(self):
        import vinted_home_handoff as handoff
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        marker = self.worker.home_handoff = handoff.HomeHandoff(clock=lambda: self.now)
        self.addCleanup(marker.close)
        self.worker.verified_ids["seller"] = "111"
        self.fetch.side_effect = home.buyer.BuyerError("Busy", reason="busy")
        self.worker.tick()
        self.assertFalse(handoff.active("111"))
        marker.begin("111")
        with patch.object(home, "enabled", return_value=False):
            self.worker.tick()
        self.assertFalse(handoff.active("111"))
        marker.begin("111")
        self.worker.discard_account_cards("seller")
        self.assertFalse(handoff.active("111"))
        marker.begin("111")
        self.worker.retry_at["seller"] = 2000
        self.now = 1003
        self.worker.tick()
        self.assertFalse(handoff.active("111"))

    def status(self, role="seller"):
        return json.loads(db.get_parameter("home_monitor_status_" + role))

    def discover(self):
        self.worker.tick()
        self.now += 1
        self.worker.tick()

    def test_listing_sqlite_lock_keeps_pending_and_existing_read_pacing(self):
        self.worker.tick()
        self.now += 1
        self.fetch.side_effect = sqlite3.OperationalError("database is locked")
        self.worker.tick()

        self.assertEqual(self.status()["code"], "storage_busy")
        self.assertEqual(self.status()["retry_at"], self.now + home.STORAGE_RETRY_SECONDS)
        self.assertEqual(len(self.worker.pending["seller"]), 1)
        self.assertEqual(list(self.worker.detail_reads["seller"]), [self.now])
        self.fetch.side_effect = None
        self.now += home.STORAGE_RETRY_SECONDS
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 2)
        self.now += home.DETAIL_SPACING_SECONDS
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 3)
        self.assertEqual(len(self.rows()), 1)

    def test_sqlite_publish_lock_retries_verified_item_without_reopening_vinted(self):
        publish = home._publish
        with patch.object(home, "_publish", side_effect=sqlite3.OperationalError("database is locked")):
            self.discover()
        self.assertEqual(self.status()["code"], "storage_busy")
        self.assertEqual(self.rows(), [])
        self.assertEqual(len(self.worker.pending_notifications["seller"]), 1)

        self.now += home.STORAGE_RETRY_SECONDS
        with patch.object(home, "_publish", wraps=publish) as retry:
            self.worker.tick()
        self.assertEqual(self.fetch.call_count, 2)
        retry.assert_called_once()
        self.assertEqual(len(self.rows()), 1)
        self.assertFalse(self.worker.pending_notifications["seller"])

    def test_sqlite_publish_lock_never_extends_verified_item_expiry(self):
        with patch.object(home, "_publish", side_effect=sqlite3.OperationalError("database is locked")):
            self.discover()
        self.now = self.age["checked_at"] + home.MAX_AGE - self.age["max_age_seconds"]
        self.worker.tick()
        self.assertFalse(self.worker.pending_notifications["seller"])
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.fetch.call_count, 2)

    def test_sqlite_status_write_can_retry_without_erasing_provider_cooldown(self):
        with closing(search_settings.connection()) as blocker:
            blocker.execute("BEGIN IMMEDIATE")
            self.worker.retry_at["seller"] = self.now + 120
            self.worker.status("seller", "rate_limited", "listing", 429)
            self.assertIn("seller", self.worker.unwritten_status)
            blocker.rollback()

        self.now += home.STORAGE_RETRY_SECONDS
        self.worker.tick()
        self.fetch.assert_not_called()
        self.assertEqual(self.status()["retry_at"], 1120)
        self.assertEqual(self.status()["http_status"], 429)
        self.assertNotIn("seller", self.worker.unwritten_status)

    def test_nonlock_sqlite_fault_retains_existing_handling(self):
        self.fetch.side_effect = sqlite3.OperationalError("no such table")
        self.worker.tick()
        self.assertEqual(self.status()["code"], "error")
        self.assertEqual(self.status()["retry_at"], self.now + 300)

    def save_verified_home_session(self, role, timestamp):
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(f"INSERT OR IGNORE INTO vinted_{role}(id) VALUES(1)")
            conn.execute(
                f"UPDATE vinted_{role} SET user_id=?,session=?,verified_at=? WHERE id=1",
                ("123" if role == "seller" else "456", b"verified-test-session", timestamp),
            )

    def test_locked_reconnect_check_preserves_wait_and_retries_locally(self):
        self.worker.retry_at["seller"] = self.now + 300
        self.worker.reconnect_wait_since["seller"] = self.now - 1
        with patch.object(db, "_connect", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertFalse(self.worker.retry_ready("seller", self.now))
        self.assertEqual(self.worker.retry_at["seller"], self.now + 300)
        self.assertEqual(self.worker.next_reconnect_check["seller"], self.now + 2)

    def test_home_wakes_after_newer_same_role_verification_even_after_restart(self):
        self.fetch.side_effect = home.buyer.BuyerError("Expired session", 401, reason="credentials")
        self.worker.tick()
        self.assertEqual(self.status()["retry_at"], self.now + 300)
        self.assertEqual(self.status()["reconnect_wait_since"], self.now)
        with closing(search_settings.connection()) as conn, conn:
            conn.execute(
                "UPDATE finder_listing_accounts SET blocked_at=? WHERE role='seller'", (self.now,)
            )
        self.save_verified_home_session("seller", self.now)
        self.fetch.reset_mock()
        self.fetch.side_effect = None

        self.now += 2
        self.save_verified_home_session("buyer", self.now)
        self.worker.tick()
        self.fetch.assert_not_called()

        self.now += 2
        self.save_verified_home_session("seller", self.now)
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.fetch.return_value = ("page", self.now)
        self.worker.tick()
        self.fetch.assert_called_once_with("seller", home.buyer.BASE + "/")
        self.assertEqual(self.status()["retry_at"], 0)
        self.assertEqual(self.status()["reconnect_wait_since"], 0)

    def test_signed_in_again_cannot_clear_vinted_rate_limit(self):
        self.fetch.side_effect = home.buyer.BuyerError(
            "Provider wait", 429, reason="rate_limited", retry_after=120
        )
        self.worker.tick()
        self.now += 5
        self.save_verified_home_session("seller", self.now)
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 1)
        self.assertEqual(self.status()["retry_at"], 1120)
        self.assertEqual(self.status()["reconnect_wait_since"], 0)

    def test_verified_reconnect_does_not_shorten_retry_after_on_401(self):
        self.fetch.side_effect = home.buyer.BuyerError(
            "Provider wait", 401, reason="credentials", retry_after=90
        )
        self.worker.tick()
        self.now += 5
        self.save_verified_home_session("seller", self.now)
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 1)
        self.assertEqual(self.status()["retry_at"], 1300)
        self.assertEqual(self.status()["reconnect_wait_since"], 0)

    def test_only_original_account_is_polled_across_multiple_intervals(self):
        self.worker.tick()
        self.assertEqual(self.fetch.call_args.args, ("seller", home.buyer.BASE + "/"))
        self.worker.pending["seller"].clear()
        self.now = 1029
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 1)
        self.now = 1030
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 1)
        self.now = 1061
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 2)
        self.assertTrue(all(call.args[0] == "seller" for call in self.fetch.call_args_list))

    @patch.dict(os.environ, MSJ_HOME_FAST="0")
    def test_fast_home_only_accelerates_after_successful_checks(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        home.parse_home.return_value["items"] = []
        speeds = {self.worker.scheduled_seconds}
        for self.now in range(1000, 1301):
            self.fetch.return_value = ("page", self.now)
            self.worker.tick()
            speeds.add(self.worker.scheduled_seconds)

        self.assertEqual(speeds, {8, 4, 2, 1})
        self.assertEqual(self.status()["target_seconds"], 1)
        self.assertEqual(self.status()["measured_seconds"], 1)
        self.assertTrue(all(call.args[0] == "seller" for call in self.fetch.call_args_list))

    @patch.dict(os.environ, MSJ_HOME_FAST="1")
    def test_one_second_refresh_after_first_success_preserves_other_targets(self):
        home.parse_home.return_value["items"] = []
        self.fetch.side_effect = lambda role, url: ("page", self.now)
        for target, delay in (("0", 60), ("3", 8), ("1", 1)):
            home.controls.save_target(target)
            self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
            self.worker.tick()
            self.assertEqual(self.worker.next_home["seller"], self.now + delay)
        self.fetch.reset_mock()
        self.now += 0.99
        self.worker.tick()
        self.fetch.assert_not_called()
        self.now = 1001
        self.worker.tick()
        self.fetch.assert_called_once_with("seller", home.buyer.BASE + "/")
        self.assertEqual(self.worker.measured_seconds["seller"], 1)

    @patch.dict(os.environ, MSJ_HOME_FAST="1")
    def test_one_second_mode_preserves_restart_wait_and_gradual_rate_recovery(self):
        home.controls.save_target("1")
        home.parse_home.return_value["items"] = []
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.tick()
        self.now += 1
        self.fetch.side_effect = home.buyer.BuyerError(
            "Cooldown", 429, reason="rate_limited", retry_after=125
        )
        self.worker.tick()
        self.assertEqual(self.status()["retry_at"], 1126)
        self.now = 1125
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.fetch.reset_mock()
        self.fetch.side_effect = lambda role, url: ("page", self.now)
        self.worker.tick()
        self.fetch.assert_not_called()
        for self.now in range(1126, 1726, 8):
            self.worker.tick()
            self.assertEqual(self.worker.scheduled_seconds, 8)
        for self.now in (1726, 1730):
            self.worker.tick()
            self.assertEqual(self.worker.scheduled_seconds, 4)

    @patch.dict(os.environ, MSJ_HOME_FAST="1")
    def test_unchecked_backlog_shares_due_home_slots_and_new_garment_stays_first(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        calls = []

        def fetch(role, url):
            calls.append((self.now, url))
            return "page", self.now

        def details(body, identity, observed, **kwargs):
            if identity != self.item["id"]:
                return {"reason": "unavailable"}
            return {"item": self.item, "age": dict(self.age, checked_at=observed)}

        self.fetch.side_effect = fetch
        home.parse_listing.side_effect = details
        old = [dict(self.item, id=str(i), title="Vintage piece", category_ids=[],
                    url=f"{home.buyer.BASE}/items/{i}-vintage-piece")
               for i in range(700, 724)]
        other = dict(self.item, id="999", category_ids=[], title="Trainers",
                     url=f"{home.buyer.BASE}/items/999-trainers")
        fresh = dict(self.item, category_ids=[], title="", url=f"{home.buyer.BASE}/items/500-top")
        for tick in range(80):
            self.now = 1000 + tick / 4
            home.parse_home.return_value["items"] = old + ([other, fresh] if self.now >= 1011 else [])
            self.worker.tick()
        refreshes = [t for t, url in calls if url == home.buyer.BASE + "/"]
        self.assertLessEqual(max(b - a for a, b in pairwise(refreshes)), 2)
        first_new_home = next(t for t in refreshes if t >= 1011)
        fresh_checks = [t for t, url in calls if url == fresh["url"]]
        self.assertEqual(len(fresh_checks), 1)
        self.assertLess(fresh_checks[0] - first_new_home, home.PRIORITY_SECONDS)
        self.assertEqual(len(calls), 20 + home.MAX_DETAILS)
        self.assertEqual([row["item_id"] for row in self.rows()], ["500"])
        self.assertTrue(any(item["id"] == "999" for item in self.worker.pending["seller"]))

    @patch.dict(os.environ, MSJ_HOME_FAST="1")
    def test_garment_words_do_not_prove_category_or_bypass_a_detail_wait(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        other = dict(self.item, category_ids=["5"], title="Vintage jacket")
        home.parse_home.return_value["items"] = [dict(other, category_ids=[])]
        home.parse_listing.side_effect = None
        home.parse_listing.return_value = {"item": other, "age": self.age}
        self.worker.detail_retry_at["seller"] = self.now + 2
        self.worker.tick()
        self.now += 1
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 1)
        self.now += 1
        self.worker.tick()
        self.assertEqual(self.worker.counts["seller"]["scope_miss"], 1)
        self.assertFalse(self.rows())

    def test_fast_home_runs_listing_checks_and_restarts_into_provider_cooldown(self):
        home.controls.save_target("1")
        calls = []

        def fetch(role, url):
            calls.append((role, url, self.now))
            return "page", self.now

        self.fetch.side_effect = fetch
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.scheduled_seconds = 1
        for quarter_second in range(240):
            self.now = 1000 + quarter_second / 4
            item_id = str(500 + quarter_second // 20)
            home.parse_home.return_value["items"] = [
                dict(self.item, id=item_id, url=f"{home.buyer.BASE}/items/{item_id}-top")
            ]
            self.worker.tick()
        listings = [at for _, url, at in calls if "/items/" in url]
        self.assertEqual(len(listings), 12)
        self.assertLessEqual(max(b - a for a, b in pairwise(listings)), 6)
        self.assertLessEqual(len(calls), 60 + home.MAX_DETAILS)
        self.assertLess(listings[0] - 1000, 1)
        self.assertGreater(sum(url == home.buyer.BASE + "/" for _, url, _ in calls), 50)

        self.now = 1061
        self.fetch.side_effect = home.buyer.BuyerError("Test cooldown", 429, reason="rate_limited", retry_after=950)
        self.worker.tick()
        self.assertEqual(self.status()["retry_at"], 2011)
        self.now = 2000
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.fetch.reset_mock()
        self.worker.tick()
        self.fetch.assert_not_called()
        self.assertEqual(self.worker.speedup_at, 2611)

    def test_fast_detail_backlog_trades_only_due_home_slots_and_respects_backoff(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.scheduled_seconds = 1
        self.worker.speedup_at = 2000
        calls = []

        def fetch(role, url):
            calls.append((self.now, url == home.buyer.BASE + "/"))
            return "page", self.now

        self.fetch.side_effect = fetch
        with patch.object(home.activity, "save_feed", return_value={}), patch.object(
            home.activity, "alerted_ids", return_value=set()
        ), patch.object(home, "parse_listing", return_value={"reason": "unavailable"}):
            for index in range(480):
                self.now = 1000 + index / 4
                home.parse_home.return_value["items"] = [
                    dict(self.item, id=str(index * 10 + i), url=f"{home.buyer.BASE}/items/{index * 10 + i}-top")
                    for i in range(6)
                ]
                self.worker.tick()

        for is_home in (True, False):
            starts = [at for at, home_read in calls if home_read == is_home]
            self.assertGreater(len(starts), 50)
            self.assertLessEqual(max(b - a for a, b in pairwise(starts)), 2)
        for at, _ in calls:
            self.assertLessEqual(sum(at - 60 < t <= at for t, _ in calls), 60 + home.MAX_DETAILS)
        self.worker.next_home["seller"] = self.now
        self.worker.last_stage["seller"] = "home"
        self.worker.rate_limit_level["seller"] = 1
        self.assertEqual(self.worker.fast_stage("seller", self.now), "home")
        self.worker.rate_limit_level["seller"] = 0
        self.worker.empty_home_at["seller"] = self.now
        self.assertEqual(self.worker.fast_stage("seller", self.now), "home")
        self.worker.empty_home_at["seller"] = None
        self.worker.detail_retry_at["seller"] = self.now + 60
        self.assertEqual(self.worker.fast_stage("seller", self.now), "home")

    def test_fresh_alert_preserves_watermark_search_and_description(self):
        self.discover()
        row = self.rows()[0]
        self.assertEqual((row["query_id"], row["item_id"]), (1, "500"))
        self.assertEqual(search_settings.get_search(1), self.search)
        with closing(search_settings.connection()) as conn:
            details = json.loads(
                conn.execute(
                    "SELECT payload FROM vinted_alert_details WHERE item_id='500'"
                ).fetchone()[0]
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM queries").fetchone()[0], 44
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM vinted_buy_attempts").fetchone()[0],
                0,
            )
        self.assertEqual(details["description"], self.item["description"])
        self.assertFalse(details["description_pending"])
        self.assertEqual(details["home_discovery"]["expires_at"], 1120)
        self.assertEqual(details["home_discovery"]["source_role"], "seller")
        self.assertEqual(details["home_discovery"]["first_seen_at"], 1000)
        self.assertEqual(details["photos"], self.item["photos"])
        self.assertEqual(self.status()["alerts"], 1)

    def test_cached_listing_inside_three_minutes_keeps_its_true_delivery_deadline(self):
        from vinted_alerts import get_details, home_discovery_fresh
        from vinted_home_transport import response_time

        origin = 1795212000
        self.now = origin + 40
        observed = response_time({"Date": "Fri, 20 Nov 2026 22:00:00 GMT", "Age": "40"}, self.now)
        self.fetch.return_value = ("page", observed)
        self.age = {"verified": True, "checked_at": observed, "max_age_seconds": 120}
        self.discover()
        row, = self.rows()
        details = get_details(row)
        self.assertEqual(details["home_discovery"]["expires_at"], origin + 60)
        self.assertTrue(home_discovery_fresh(details, now=origin + 59))
        self.assertFalse(home_discovery_fresh(details, now=origin + 60))

    def test_old_unknown_future_and_cached_age_cannot_alert(self):
        for age in (
            {"verified": False, "checked_at": 1000, "max_age_seconds": None},
            {"verified": True, "checked_at": 1000, "max_age_seconds": 240},
            {"verified": True, "checked_at": 1000, "max_age_seconds": 180},
            {"verified": True, "checked_at": 1000, "max_age_seconds": float("nan")},
        ):
            with self.subTest(age=age):
                self.age = age
                self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
                self.discover()
                self.assertEqual(self.rows(), [])
        self.assertFalse(
            home._publish(
                self.item,
                self.search,
                self.match,
                {"verified": True, "checked_at": 2000, "max_age_seconds": 60},
                "seller",
                now=1000,
            )
        )
        self.assertFalse(
            home._publish(
                self.item,
                self.search,
                self.match,
                {"verified": True, "checked_at": 800, "max_age_seconds": 60},
                "seller",
                now=1000,
            )
        )

    def test_original_feed_and_searches_share_global_deduplication(self):
        self.discover()
        self.now = 1030
        self.worker.tick()
        self.assertNotIn("buyer", self.worker.pending)
        self.assertEqual(len(self.rows()), 1)
        self.assertFalse(
            db.add_item_to_db(
                id="500",
                title="same",
                query_id=2,
                price="5",
                timestamp=1000,
                photo_url=None,
            )
        )
        self.assertEqual(len(self.rows()), 1)

    def test_disabled_performs_no_reads(self):
        db.set_parameter("home_monitor_enabled", "0")
        self.worker.tick()
        self.fetch.assert_not_called()
        self.assertEqual(self.rows(), [])

    def test_disable_during_detail_does_not_enqueue(self):
        self.worker.tick()

        def disable(*args):
            db.set_parameter("home_monitor_enabled", "0")
            return "page", 1000

        self.fetch.side_effect = disable
        self.now += 1
        self.worker.tick()
        self.assertEqual(self.rows(), [])

    def test_challenge_stops_role_without_replay_or_raw_error(self):
        self.fetch.side_effect = home.buyer.BuyerError(
            "SECRET should not be logged", reason="security_challenge", status=403
        )
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 1)
        self.assertEqual(self.status()["code"], "security_challenge")
        self.assertNotIn("SECRET", db.get_parameter("home_monitor_status_seller"))
        self.now += 1
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 1)
        self.assertFalse(self.worker.pending["seller"])

    def test_busy_account_returns_unused_page_slot_and_rechecks_feed_in_five_seconds(self):
        self.fetch.side_effect = [home.buyer.BuyerError("Local account lock", reason="busy"),
                                  ("home", 1005.0)]
        self.worker.tick()
        self.assertEqual(self.status()["code"], "busy")
        self.assertFalse(self.worker.page_reads["seller"])
        self.now = 1004
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 1)
        self.now = 1005
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 2)
        self.assertEqual(self.fetch.call_args.args, ("seller", home.buyer.BASE + "/"))
        self.assertEqual(list(self.worker.page_reads["seller"]), [1005])
        self.assertEqual(self.status()["code"], "checked")

    @patch.dict(os.environ, MSJ_HOME_FAST="1")
    def test_one_second_local_lock_retry_is_bounded_and_reports_at_most_once_per_second(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        home.parse_home.return_value["items"] = []
        self.fetch.side_effect = home.buyer.BuyerError("Local account lock", reason="busy")
        with patch.object(home.logger, "info") as log:
            for i in range(14):
                self.worker.tick()
                self.assertFalse(self.worker.page_reads["seller"])
                delay = 0.15 if i < 12 else 1
                self.assertAlmostEqual(self.worker.wait_seconds(), delay)
                if i == 5:
                    self.assertEqual(self.status()["checked_at"], 1000)
                self.now += delay / 2
                self.worker.tick()
                self.assertEqual(self.fetch.call_count, i + 1)
                self.now = self.worker.retry_at["seller"]
            self.assertEqual(sum(call.args[0] == home.STATUS_LOG for call in log.call_args_list), 3)
        self.fetch.side_effect = lambda role, url: ("page", self.now)
        self.worker.tick()
        first = self.now
        self.assertEqual(list(self.worker.page_reads["seller"]), [first])
        self.assertAlmostEqual(self.worker.wait_seconds(), 1)
        self.now += 0.9
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 15)
        self.now = first + 1
        self.fetch.side_effect = home.buyer.BuyerError("Owner purchase waiting", reason="busy")
        self.worker.tick()
        self.assertAlmostEqual(self.worker.wait_seconds(), 0.15)
        self.assertEqual(list(self.worker.page_reads["seller"]), [first])

    @patch.dict(os.environ, MSJ_HOME_FAST="1")
    def test_local_lock_releases_borrowed_detail_slot_then_rechecks_the_same_card_once(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.tick()
        self.worker.detail_reads["seller"].extend([999] * home.MAX_DETAILS)
        self.now = 1001
        self.fetch.side_effect = [home.buyer.BuyerError("Purchase waiting", reason="busy"),
                                  ("page", 1001.15)]
        self.worker.tick()
        self.assertAlmostEqual(self.worker.wait_seconds(), 0.15)
        self.assertEqual(len(self.worker.detail_reads["seller"]), home.MAX_DETAILS)
        self.assertEqual(list(self.worker.page_reads["seller"]), [1000])
        self.now = self.worker.retry_at["seller"]
        self.worker.tick()
        self.assertEqual([call.args[1] for call in self.fetch.call_args_list[1:]], [self.item["url"]] * 2)
        self.assertAlmostEqual(self.worker.next_home["seller"], self.now + 1)
        self.assertEqual(len(self.worker.detail_reads["seller"]), home.MAX_DETAILS + 1)
        self.assertEqual([row["item_id"] for row in self.rows()], ["500"])

    @patch.dict(os.environ, MSJ_HOME_FAST="1")
    def test_long_purchase_wait_keeps_unchecked_detail_eligible_without_redating_it(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.tick()
        candidate = dict(self.worker.pending["seller"][0])
        self.worker.detail_reads["seller"].extend([999] * home.MAX_DETAILS)
        self.now = 1001
        self.fetch.side_effect = home.buyer.BuyerError("Purchase waiting", reason="busy")
        self.worker.tick()
        self.assertEqual(list(self.worker.page_reads["seller"]), [1000])
        self.assertEqual(len(self.worker.detail_reads["seller"]), home.MAX_DETAILS)
        self.assertFalse(self.rows())

        # The priority window elapsed while an owner purchase held the account.
        # Retain the original timestamp/deadline and borrow only the due Home GET.
        self.now = 1013
        self.age["checked_at"] = self.now
        self.fetch.side_effect = lambda role, url: ("page", self.now)
        self.worker.tick()
        self.assertEqual(self.fetch.call_args.args, ("seller", self.item["url"]))
        self.assertEqual(list(self.worker.page_reads["seller"]), [1000, 1013])
        self.assertEqual(len(self.worker.detail_reads["seller"]), home.MAX_DETAILS + 1)
        self.assertEqual(self.worker.next_home["seller"], 1014)
        self.assertEqual(candidate["_home_first_seen_at"], 1000)
        self.assertEqual(candidate["_home_verify_until"], 1180)
        with closing(search_settings.connection()) as conn:
            details = json.loads(conn.execute(
                "SELECT payload FROM vinted_alert_details WHERE item_id='500'"
            ).fetchone()[0])
        self.assertEqual(details["home_discovery"]["first_seen_at"], 1000)
        self.assertEqual([row["item_id"] for row in self.rows()], ["500"])
        calls = self.fetch.call_count
        self.now = 1013.5
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, calls)

    @patch.dict(os.environ, MSJ_HOME_FAST="1")
    def test_unknown_card_at_thirteen_seconds_borrows_home_slot_and_keeps_bounded_handoff(self):
        import vinted_home_handoff as handoff
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.home_handoff = handoff.HomeHandoff(clock=lambda: self.now)
        self.addCleanup(self.worker.home_handoff.close)
        self.worker.verified_ids["seller"] = "111"
        unknown = dict(self.item, title="Vintage adidas zip up", category_ids=[],
                       url=f"{home.buyer.BASE}/items/500-vintage-adidas-zip-up")
        self.assertEqual(home.detail_priority(unknown), 2)
        home.parse_home.return_value["items"] = [unknown]
        self.worker.tick()
        self.worker.detail_reads["seller"].extend([999] * home.MAX_DETAILS)
        original = dict(self.worker.pending["seller"][0])
        self.assertTrue(self.worker.keep_home_handoff("seller"))
        self.assertTrue(handoff.active("111"))
        self.assertEqual(self.worker.home_handoff.until, 1003)

        # The ordinary six-detail allowance stays full until 1059. An unknown
        # card must use the next due Home slot rather than wait for that minute.
        self.now = 1013
        self.age["checked_at"] = self.now
        self.fetch.side_effect = lambda role, url: ("page", self.now)
        self.worker.tick()
        self.assertEqual([call.args[1] for call in self.fetch.call_args_list],
                         [home.buyer.BASE + "/", unknown["url"]])
        self.assertEqual(list(self.worker.page_reads["seller"]), [1000, 1013])
        self.assertEqual(len(self.worker.detail_reads["seller"]), home.MAX_DETAILS + 1)
        self.assertEqual(self.worker.next_home["seller"], 1014)
        self.assertEqual(original["_home_first_seen_at"], 1000)
        self.assertEqual(original["_home_verify_until"], 1180)
        self.assertFalse(handoff.active("111"))
        self.assertEqual([row["item_id"] for row in self.rows()], ["500"])
        self.now = 1013.5
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 2)
        self.now = 1014
        self.worker.tick()
        self.assertEqual(self.fetch.call_args.args, ("seller", home.buyer.BASE + "/"))
        self.assertEqual(self.fetch.call_count, 3)

    @patch.dict(os.environ, MSJ_HOME_FAST="1")
    def test_unknown_shared_card_still_needs_verified_category_size_and_fresh_age(self):
        home.controls.save_target("1")
        unknown = dict(self.item, title="Vintage adidas zip up", category_ids=[],
                       url=f"{home.buyer.BASE}/items/500-vintage-adidas-zip-up")
        cases = (
            ("other category", dict(self.item, category_ids=["5"]), self.age),
            ("excluded size", dict(self.item, size_title="XXL"), self.age),
            ("unverified age", self.item, {"verified": False}),
            ("expired age", self.item, dict(self.age, max_age_seconds=181)),
        )
        for reason, item, age in cases:
            with self.subTest(reason=reason):
                self.now = 1000
                self.fetch.reset_mock()
                self.fetch.side_effect = lambda role, url: ("page", self.now)
                home.parse_home.return_value["items"] = [unknown]
                self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
                self.worker.tick()
                self.worker.detail_reads["seller"].extend([999] * home.MAX_DETAILS)
                self.now = 1013
                with patch.object(home, "parse_listing", return_value={"item": item, "age": age}):
                    self.worker.tick()
                self.assertEqual(self.fetch.call_args.args, ("seller", unknown["url"]))
                self.assertFalse(self.rows())

    @patch.dict(os.environ, MSJ_HOME_FAST="1")
    def test_delayed_extra_detail_slot_does_not_admit_expired_cards_or_rechecks(self):
        import vinted_home_handoff as handoff
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.home_handoff = handoff.HomeHandoff(clock=lambda: self.now)
        self.addCleanup(self.worker.home_handoff.close)
        self.worker.verified_ids["seller"] = "111"
        home.parse_home.return_value["items"] = [dict(
            self.item, title="Vintage adidas zip up", category_ids=[],
            url=f"{home.buyer.BASE}/items/500-vintage-adidas-zip-up")]
        self.worker.tick()
        self.worker.detail_reads["seller"].extend([999] * home.MAX_DETAILS)
        card = self.worker.pending["seller"][0]
        self.now = 1010
        self.worker.home_handoff.begin("111")
        self.assertEqual(self.worker.fast_stage("seller", self.now), "listing")
        self.assertTrue(self.worker.keep_home_handoff("seller"))
        card["title"] = "Trainers"
        self.assertEqual(self.worker.fast_stage("seller", self.now), "home")
        self.assertFalse(self.worker.keep_home_handoff("seller"))
        card["title"] = "Vintage adidas zip up"
        self.worker.recheck_until[card["id"]] = 1180
        self.assertEqual(self.worker.fast_stage("seller", self.now), "home")
        self.assertFalse(self.worker.keep_home_handoff("seller"))
        self.worker.recheck_until.clear()
        self.worker.detail_retry_at["seller"] = 1020
        self.assertEqual(self.worker.fast_stage("seller", self.now), "home")
        self.assertFalse(self.worker.keep_home_handoff("seller"))
        self.worker.detail_retry_at["seller"] = 0
        self.worker.rate_limit_level["seller"] = 1
        self.assertEqual(self.worker.fast_stage("seller", self.now), "home")
        self.assertFalse(self.worker.keep_home_handoff("seller"))
        self.worker.rate_limit_level["seller"] = 0
        card["_home_verify_until"] = 1011
        self.now = 1011
        self.assertFalse(self.worker.keep_home_handoff("seller"))
        self.assertEqual(self.worker.fast_stage("seller", self.now), "home")
        self.assertFalse(self.worker.pending["seller"])
        self.assertFalse(self.rows())

    @patch.dict(os.environ, MSJ_HOME_FAST="1")
    def test_busy_with_http_wait_uses_provider_deadline_not_local_retries(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.fetch.side_effect = home.buyer.BuyerError("Provider", status=429, reason="busy", retry_after=130)
        self.worker.tick()
        self.assertEqual(self.status()["retry_at"], 1130)
        self.assertEqual(self.status()["code"], "rate_limited")
        self.assertEqual(list(self.worker.page_reads["seller"]), [1000])
        self.now = 1129
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 1)

    def test_short_local_retry_requires_both_opt_in_and_one_second_target(self):
        for flag, target in (("0", "1"), ("1", "3")):
            home.controls.save_target(target)
            with patch.dict(os.environ, MSJ_HOME_FAST=flag):
                self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
            self.fetch.side_effect = home.buyer.BuyerError("Local account lock", reason="busy")
            self.worker.tick()
            self.assertEqual(self.worker.retry_at["seller"], self.now + 1)
            self.now += 1

    def test_provider_cooldown_survives_worker_restart(self):
        self.fetch.side_effect = home.buyer.BuyerError(
            "private challenge", reason="rate_limited", status=429, retry_after=1800
        )
        self.worker.tick()
        self.assertEqual(self.status()["retry_at"], 2800)
        restarted_fetch = Mock(return_value=("page", self.now))
        restarted = home.Monitor(clock=lambda: self.now, fetch=restarted_fetch)
        restarted.tick()
        restarted_fetch.assert_not_called()
        self.now = 1030
        restarted.tick()
        restarted_fetch.assert_not_called()
        self.assertEqual(restarted.retry_at["seller"], 2800)

    def test_signed_in_empty_feed_retries_at_normal_cadence_and_backs_off_if_repeated(self):
        empty = {"reason": "home_cards_unavailable", "authenticated": True, "items": []}
        with patch.object(home, "parse_home", return_value=empty):
            for delay in (60, 120, 240, 300, 300):
                self.worker.tick()
                self.assertEqual(self.status()["retry_at"], self.now + delay)
                self.assertEqual(self.status()["code"], "source_unavailable")
                self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
                before = self.fetch.call_count
                self.now += delay - 1
                self.worker.tick()
                self.assertEqual(self.fetch.call_count, before)
                self.now += 1
        self.worker.tick()
        self.assertEqual(self.status()["code"], "checked")
        self.assertEqual(self.status()["read_delays"]["home"], 0)
        self.assertFalse(self.rows())
        self.now += home.INTERVAL
        with patch.object(home, "parse_home", return_value=empty):
            self.worker.tick()
        self.assertEqual(self.status()["retry_at"], self.now + 60)

    def test_empty_feed_without_confirmed_signin_keeps_full_pause(self):
        empty = {"reason": "home_cards_unavailable", "items": [],
                 "shape": {"home_cards_with_uk_link_and_price": 25}}
        with patch.object(home, "parse_home", return_value=empty):
            self.worker.tick()
        self.assertEqual(self.status()["retry_at"], self.now + 300)
        self.assertEqual(self.status()["read_delays"]["home"], 0)

    def test_parse_empty_with_attributed_priced_home_cards_retries_each_minute(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        empty = {"reason": "home_cards_unavailable", "authenticated": True, "items": [],
                 "shape": {"home_cards_with_uk_link_and_price": 25}}
        with patch.object(home, "parse_home", return_value=empty):
            for attempt in range(4):
                self.worker.tick()
                self.assertEqual(self.status()["retry_at"], self.now + 60)
                self.assertEqual(self.status()["code"], "source_unavailable")
                self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
                self.now += 59
                self.worker.tick()
                self.assertEqual(self.fetch.call_count, attempt + 1)
                self.now += 1
            # Independent counts on the same page do not establish same-card provenance.
            empty["shape"] = {"home_links": 25, "cards_with_uk_link_and_price": 25}
            self.worker.tick()
            self.assertEqual(self.status()["retry_at"], self.now + 300)
            self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
            self.now += 60
            self.worker.tick()
            self.assertEqual(self.fetch.call_count, 5)
        self.now += 240
        self.fetch.side_effect = home.buyer.BuyerError("Provider wait", status=429, reason="rate_limited", retry_after=900)
        self.worker.tick()
        self.assertEqual(self.status()["retry_at"], self.now + 900)
        self.assertFalse(self.rows())

    def test_fast_authenticated_empty_home_keeps_fresh_pending_listing_and_home_failure(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.scheduled_seconds = 1
        self.worker.tick()
        self.worker.next_detail_at["seller"] = 1003
        self.now = 1001
        empty = {"reason": "home_cards_unavailable", "authenticated": True, "items": []}
        with patch.object(home, "parse_home", return_value=empty):
            self.worker.tick()
            self.now = 1003
            with self.assertLogs(home.logger, level="INFO") as logs:
                self.worker.tick()
            self.assertTrue(any("code=checked" in entry and "stage=listing" in entry for entry in logs.output))
            self.assertEqual(len(self.rows()), 1)
            self.assertEqual(self.fetch.call_args.args, ("seller", self.item["url"]))
            for key, value in {"code": "source_unavailable", "stage": "home", "checked_at": 1001,
                               "last_detail_ok": 1003, "retry_at": 1061}.items():
                self.assertEqual(self.status()[key], value)
            self.now = 1060
            self.worker.tick()
            self.assertEqual(self.fetch.call_count, 3)
            restarted = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
            restarted.tick()
            self.assertEqual(self.fetch.call_count, 3)
        self.now = 1061
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 4)
        self.assertEqual(self.status()["code"], "checked")
        self.assertEqual(self.status()["stage"], "home")

    def test_fast_empty_home_keeps_age_limit_and_discards_queue_if_signin_unconfirmed(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.scheduled_seconds = 1
        self.worker.tick()
        self.worker.next_detail_at["seller"] = 1003
        self.now = 1001
        empty = {"reason": "home_cards_unavailable", "authenticated": True, "items": []}
        with patch.object(home, "parse_home", return_value=empty):
            self.worker.tick()
        self.age["max_age_seconds"] = 180
        self.now = 1003
        self.worker.tick()
        self.assertFalse(self.rows())
        self.assertEqual(self.status()["age_expired"], 1)
        self.now = 1061
        home.parse_home.return_value["items"] = [dict(self.item, id="501")]
        self.worker.tick()
        self.assertEqual(len(self.worker.pending["seller"]), 1)
        self.worker.next_detail_at["seller"] = 1065
        self.now = 1062
        with patch.object(home, "parse_home", return_value=dict(empty, authenticated=False)):
            self.worker.tick()
        self.assertFalse(self.worker.pending["seller"])
        self.assertEqual(self.status()["retry_at"], 1362)
        self.now = 1070
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 5)
        self.assertFalse(self.rows())

    def test_fast_authenticated_empty_home_skips_pending_card_past_its_deadline(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.scheduled_seconds = 1
        home.parse_home.return_value["items"] = [dict(self.item, home_created_at=825)]
        self.worker.tick()
        self.worker.next_detail_at["seller"] = 1006
        self.now = 1001
        empty = {"reason": "home_cards_unavailable", "authenticated": True, "items": []}
        with patch.object(home, "parse_home", return_value=empty):
            self.worker.tick()
            self.now = 1006
            self.worker.tick()
        self.assertFalse(self.worker.pending["seller"])
        self.assertEqual(self.fetch.call_count, 2)
        self.assertFalse(self.rows())
        self.assertEqual(self.status()["retry_at"], 1061)

    def test_transient_read_failures_back_off_per_stage_and_honour_provider_delay(self):
        self.fetch.side_effect = home.buyer.BuyerError("temporary", reason="network")
        self.worker.tick()
        self.assertEqual(self.status()["retry_at"], 1060)
        self.now = 1060
        self.fetch.side_effect = None
        self.worker.tick()
        self.assertEqual(self.status()["read_delays"]["home"], 0)
        for identity, (expected_delay, requested) in enumerate(((60, 0), (120, 0), (310, 310)), 501):
            self.now += 1
            self.fetch.side_effect = home.buyer.BuyerError("unavailable", status=503, reason="unreadable", retry_after=requested)
            self.worker.tick()
            self.assertEqual(self.status()["retry_at"], self.now + expected_delay)
            self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
            self.now += expected_delay
            self.fetch.side_effect = None
            # A new recommendation still has to be checked after each wait.
            self.item.update(id=str(identity), url=f"https://www.vinted.co.uk/items/{identity}")
            self.worker.tick()
            self.assertEqual(self.status()["stage"], "home")
        self.now += 1
        self.worker.tick()
        self.assertEqual(self.status()["read_delays"], {"home": 0, "listing": 0})

    def test_identity_network_error_keeps_full_account_cooldown(self):
        self.fetch.side_effect = home.buyer.BuyerError("temporary", reason="network", stage="identity")
        self.worker.tick()
        self.assertEqual(self.status()["retry_at"], 1300)

    def test_unanswered_identity_rechecks_with_backoff_until_home_success(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.scheduled_seconds = 1
        self.fetch.side_effect = home.HomeReadTimeout("identity")
        for count, delay in enumerate((5, 10, 20), 1):
            self.worker.tick()
            self.assertEqual(self.status()["retry_at"], self.now + delay)
            self.assertEqual(self.status()["reconnect_wait_since"], 0)
            self.now += delay - 1
            self.worker.tick()
            self.assertEqual(self.fetch.call_count, count)
            self.now += 1
        self.fetch.side_effect = None
        self.fetch.return_value = ("page", self.now)
        self.worker.tick()
        self.assertEqual(self.status()["code"], "checked")
        self.assertEqual(self.status()["read_delays"]["home"], 0)

    def test_identity_timeout_during_rate_recovery_keeps_full_hold(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.scheduled_seconds = 1
        self.worker.rate_limit_level["seller"] = 1
        self.fetch.side_effect = home.HomeReadTimeout("identity")
        self.worker.tick()
        self.assertEqual(self.status()["retry_at"], self.now + 300)
        self.assertEqual(self.status()["reconnect_wait_since"], 0)

    def test_timed_out_home_backs_off_across_restart_then_resets_after_success(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.scheduled_seconds = 1
        self.fetch.side_effect = home.HomeReadTimeout("request")
        for i, delay in enumerate((5, 10, 20, 40, 80, 160, 300, 300), 1):
            self.worker.tick()
            self.assertEqual(self.status()["retry_at"], self.now + delay)
            if i == 3:
                self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
            self.now += delay - 1
            self.worker.tick()
            self.assertEqual(self.fetch.call_count, i)
            self.now += 1
        self.fetch.side_effect = None
        self.fetch.return_value = ("page", self.now)
        self.worker.tick()
        self.assertEqual(self.status()["read_delays"]["home"], 0)
        self.assertEqual(self.status()["code"], "checked")

    def test_timeout_on_one_listing_leaves_home_active_and_keeps_age_deadline(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.scheduled_seconds = 1
        self.worker.tick()
        deadline = self.worker.pending["seller"][0]["_home_verify_until"]
        self.now += 1
        self.fetch.side_effect = home.HomeReadTimeout("listing_page")
        self.worker.tick()
        self.assertEqual(self.status()["detail_retry_at"], self.now + 5)
        self.assertEqual(self.status()["retry_at"], 0)
        self.now += 1
        self.fetch.side_effect = None
        self.fetch.return_value = ("page", self.now)
        self.worker.tick()
        self.assertEqual(self.fetch.call_args.args[1], home.buyer.BASE + "/")
        self.assertEqual(self.worker.pending["seller"][0]["_home_verify_until"], deadline)
        self.now += 4
        self.worker.tick()
        self.assertEqual(self.status()["detail_retry_at"], 0)
        self.assertEqual([row["item_id"] for row in self.rows()], ["500"])

    def test_identity_outage_waits_for_independent_same_role_verification(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.scheduled_seconds = 1
        self.fetch.side_effect = home.buyer.BuyerError("timeout", reason="network", stage="identity")
        self.worker.tick()
        self.assertEqual(self.status()["retry_at"], self.now + 300)
        self.save_verified_home_session("seller", self.now)
        self.save_verified_home_session("buyer", self.now + 2)
        self.now += 5
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 1)
        self.save_verified_home_session("seller", self.now + 1)
        self.now += 2
        self.fetch.side_effect = None
        self.fetch.return_value = ("page", self.now)
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 2)
        self.assertEqual(self.status()["code"], "checked")
        self.assertEqual(self.status()["reconnect_wait_since"], 0)

    def test_fast_recovery_excludes_provider_waits_and_rate_recovery(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.scheduled_seconds = 1
        self.fetch.side_effect = home.buyer.BuyerError(
            "wait", reason="network", stage="identity", retry_after=360
        )
        self.worker.tick()
        self.assertEqual(self.status()["retry_at"], self.now + 360)
        self.assertEqual(self.status()["reconnect_wait_since"], 0)
        self.now += 360
        self.worker.rate_limit_level["seller"] = 1
        self.fetch.side_effect = home.HomeReadTimeout("request")
        self.worker.tick()
        self.assertEqual(self.status()["retry_at"], self.now + 60)

    def test_optional_listing_failures_cannot_silence_verified_home_cards(self):
        first = dict(self.item, id="700", home_available=True, home_created_at=1055)
        second = dict(first, id="701", home_created_at=1115)
        stale = dict(first, id="702", home_created_at=800)
        book = dict(first, id="703", category_ids=["2309", "3037"])
        cards = [self.item]
        self.fetch.side_effect = lambda role, url: ("page", self.now)
        with patch.object(home, "parse_home", return_value={"reason": "ok", "items": cards}):
            self.worker.tick()
            for at, delay in ((1001, 60), (1061, 120)):
                self.now = at
                with patch.object(self.worker, "fetch", side_effect=home.buyer.BuyerError(
                    "temporary", reason="network", stage="listing_page"
                )):
                    self.worker.tick()
                self.assertEqual(self.status()["code"], "listing_deferred")
                self.assertEqual(self.status()["detail_retry_at"], at + delay)
                self.assertEqual(self.status()["retry_at"], 0)
                if at == 1001:
                    cards.extend([first, stale, book])
                    self.now = 1060
                    self.worker.tick()
                    self.assertEqual([r["item_id"] for r in self.rows()], ["700"])
            self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
            self.now = 1120
            cards.append(second)
            self.worker.tick()
            self.now = 1121
            self.worker.tick()
            self.assertEqual({r["item_id"] for r in self.rows()}, {"700", "701"})
            self.assertTrue(all(call.args == ("seller", home.buyer.BASE + "/") for call in self.fetch.call_args_list))
            self.now = 1180
            newly_listed = dict(self.item, id="704", url="https://www.vinted.co.uk/items/704")
            cards.append(newly_listed)
            self.worker.tick()
            self.now = 1181
            self.worker.tick()
            self.assertEqual(self.fetch.call_args.args, ("seller", newly_listed["url"]))
            self.assertEqual(self.status()["detail_retry_at"], 0)
            self.assertEqual(self.status()["last_detail_ok"], 1181)

    def test_fast_listing_timeout_retains_rotated_card_until_detail_retry(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.scheduled_seconds = 1
        self.worker.tick()
        self.now = 1001
        self.fetch.side_effect = home.buyer.BuyerError(
            "Timeout", reason="network", stage="listing_page"
        )
        self.worker.tick()
        self.assertEqual(self.worker.detail_retry_at["seller"], 1061)
        self.assertEqual(self.worker.pending["seller"][0]["_home_verify_until"], 1180)

        home.parse_home.return_value["items"] = [dict(self.item, id="501", home_available=False)]
        self.fetch.side_effect = lambda role, url: ("page", self.now)
        for self.now in (1002, 1060):
            self.worker.tick()
            self.assertEqual(self.fetch.call_args.args, ("seller", home.buyer.BASE + "/"))
        self.now = 1061
        self.age["checked_at"] = self.now
        self.worker.tick()
        self.assertEqual(self.fetch.call_args.args, ("seller", self.item["url"]))
        self.assertEqual([row["item_id"] for row in self.rows()], ["500"])

    def test_fast_home_rate_limit_keeps_cards_without_shortening_provider_wait(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.scheduled_seconds = 1
        self.worker.tick()
        self.worker.next_detail_at["seller"] = 1005
        self.now = 1001
        self.fetch.side_effect = home.buyer.BuyerError(
            "Provider wait", 429, reason="rate_limited", stage="request", retry_after=75
        )
        self.worker.tick()
        self.assertEqual(self.status()["retry_at"], 1076)
        self.assertEqual(self.worker.pending["seller"][0]["_home_verify_until"], 1180)

        home.parse_home.return_value["items"] = [dict(self.item, id="501", home_available=False)]
        self.fetch.side_effect = lambda role, url: ("page", self.now)
        self.now = 1075
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 2)
        self.now = 1076
        self.worker.tick()
        self.assertEqual(self.fetch.call_args.args, ("seller", home.buyer.BASE + "/"))
        self.now = self.worker.next_detail_at["seller"]
        self.age["checked_at"] = self.now
        self.worker.tick()
        self.assertEqual(self.fetch.call_args.args, ("seller", self.item["url"]))
        self.assertEqual([row["item_id"] for row in self.rows()], ["500"])

    def test_fast_account_change_discards_pending_before_fetch_or_publication(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        account_id = "test-identity-1"

        def ready(role, *, verified_ids):
            verified_ids[role] = account_id

        with patch.object(home, "_account_ready", side_effect=ready):
            self.worker.tick()
            self.assertTrue(self.worker.pending["seller"])
            self.worker.pending_notifications["seller"]["500"] = (self.item, self.age)
            account_id = "test-identity-2"
            self.now = 1001
            self.worker.tick()
        self.assertEqual(self.fetch.call_count, 1)
        self.assertFalse(self.worker.pending["seller"])
        self.assertFalse(self.worker.pending_notifications["seller"])
        self.assertFalse(self.rows())

    def test_fast_read_during_verified_account_change_cannot_publish(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.verified_ids["seller"] = "test-identity-1"
        self.worker.pending["seller"].append(self.item)
        self.worker.pending_notifications["seller"]["500"] = (self.item, self.age)
        client = Mock(_verified_session=("test-identity-2", None, None))
        with patch.object(self.worker.reader, "client", client), patch.object(
            self.worker.reader, "fetch", return_value=("page", self.now)
        ):
            with self.assertRaises(home.buyer.BuyerError) as error:
                self.worker.read_page("seller", self.item["url"])
        self.assertEqual(error.exception.reason, "account_changed")
        self.assertFalse(self.worker.pending["seller"])
        self.assertFalse(self.worker.pending_notifications["seller"])
        self.assertFalse(self.rows())

    def test_wait_or_account_denial_from_a_listing_still_stops_every_seller_read(self):
        for reason, status, wait in (("rate_limited", 429, 420), ("unreadable", 503, 420),
                                     ("security_challenge", 503, 0), ("credentials", 401, 0),
                                     ("unreadable", 404, 420)):
            with self.subTest(reason=reason, status=status):
                with closing(search_settings.connection()) as conn, conn:
                    conn.execute("DELETE FROM parameters WHERE key='home_monitor_status_seller'")
                    conn.execute("DELETE FROM vinted_home_pages WHERE role='seller'")
                self.now += 1000
                self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
                self.fetch.side_effect = None
                self.worker.tick()
                self.now += 1
                self.fetch.side_effect = home.buyer.BuyerError("refused", reason=reason, status=status,
                                                              stage="listing_page", retry_after=wait)
                self.worker.tick()
                self.assertEqual(self.status()["retry_at"], self.now + (wait or 300))
                restart = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
                self.now += (wait or 300) - 1
                count = self.fetch.call_count
                restart.tick()
                self.assertEqual(self.fetch.call_count, count)

    def test_listing_limit_resumes_with_home_then_spaces_details_across_restart(self):
        self.worker.tick()
        self.now = 1001
        self.fetch.side_effect = home.buyer.BuyerError("limited", status=429, reason="rate_limited", retry_after=85)
        self.worker.tick()
        self.assertEqual(self.status()["retry_at"], 1086)
        self.assertEqual(self.status()["rate_limit_level"], 1)
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.fetch.reset_mock(side_effect=True)
        self.now = 1085
        self.worker.tick()
        self.fetch.assert_not_called()
        self.now = 1086
        self.worker.tick()
        self.fetch.assert_called_once_with("seller", home.buyer.BASE + "/")
        self.now = 1095
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 1)
        self.now = 1096
        self.fetch.side_effect = home.buyer.BuyerError("limited", status=429, reason="rate_limited")
        self.worker.tick()
        self.assertEqual(self.fetch.call_args.args, ("seller", self.item["url"]))
        self.assertEqual(self.status()["retry_at"], 1216)
        self.assertEqual(self.status()["rate_limit_level"], 2)
        self.fetch.reset_mock(side_effect=True)
        self.now = 1215
        self.worker.tick()
        self.fetch.assert_not_called()
        self.now = 1216
        self.worker.tick()
        self.fetch.assert_called_once_with("seller", home.buyer.BASE + "/")
        self.assertEqual(self.status()["rate_limit_level"], 2)
        self.now = 1816
        self.worker.tick()
        self.assertEqual(self.status()["rate_limit_level"], 1)

    def test_single_429_without_a_delay_and_verified_card_after_recovery(self):
        self.fetch.side_effect = home.buyer.BuyerError("limited", status=429, reason="rate_limited")
        self.worker.tick()
        self.assertEqual(self.status()["retry_at"], 1060)
        self.fetch.side_effect = None
        self.now = 1060
        self.fetch.return_value = ("home", self.now)
        card = dict(self.item, home_available=True, home_created_at=1050)
        unknown = dict(self.item, id="501", category_ids=[])
        unavailable = dict(self.item, id="504", home_available=False)
        known = dict(self.item, id="499")
        with patch.object(home, "parse_home", return_value={"reason": "ok", "items": [unknown, unavailable, known, card]}):
            self.worker.tick()
        self.assertEqual([row["item_id"] for row in self.rows()], ["500"])
        self.assertEqual([item["id"] for item in self.worker.pending["seller"]], ["499", "501"])
        self.assertEqual(self.fetch.call_count, 2)

    def test_busy_optional_guide_read_still_queues_a_verified_home_recommendation(self):
        with patch.object(home, "active_searches", side_effect=sqlite3.OperationalError("busy")) as guides:
            self.discover()
        guides.assert_called_once()
        row, = self.rows()
        self.assertEqual(row["item_id"], "500")
        self.assertIsNone(row["query_id"])
        self.assertEqual(self.worker.retry_at["seller"], 0)
        self.assertEqual(self.status()["code"], "checked")

    def test_expiring_reads_allow_a_second_home_page_to_find_a_new_listing(self):
        cards = [dict(self.item, id=str(i), url=f"https://www.vinted.co.uk/items/{i}")
                 for i in range(500, 525)]
        self.worker.examined.update({c["id"]: 980 for c in cards[:23]})
        previous_reads = [946, 951, 956, 961]
        self.worker.page_reads["seller"].extend(previous_reads)
        read_times = list(previous_reads)
        def fetch(role, url):
            self.assertEqual(role, "seller")
            read_times.append(self.now)
            return "page", self.now

        fresh = dict(self.item, id="625", url="https://www.vinted.co.uk/items/625",
                     home_available=True, home_created_at=1030)
        self.age["max_age_seconds"] = 600
        self.fetch.side_effect = fetch
        with patch.object(home, "parse_home", side_effect=[
            {"reason": "ok", "items": cards}, {"reason": "ok", "items": cards[1:] + [fresh]}
        ]) as pages:
            for instant in range(1000, 1033):
                self.now = instant
                self.worker.tick()
        self.assertEqual(pages.call_count, 2)
        self.assertEqual([r["item_id"] for r in self.rows()], ["625"])
        for instant in read_times:
            self.assertLessEqual(sum(instant - 60 < t <= instant for t in read_times), home.PAGE_BUDGET)

    def test_restart_skips_proven_old_cards_and_checks_the_new_card_first(self):
        old = [dict(self.item, id=str(i), url=f"https://www.vinted.co.uk/items/{i}")
               for i in range(900, 924)]
        home.activity.save_feed("seller", old, 998, seen_at=1000)
        home.activity.save_feed("seller", old, 1177, seen_at=1179)
        self.now = 1180
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.fetch.side_effect = lambda *args: ("page", self.now)
        self.age = {"verified": True, "checked_at": 1181, "max_age_seconds": 60}
        with patch.object(home, "parse_home", return_value={"reason": "ok", "items": old + [self.item]}):
            self.worker.tick()
        self.assertEqual(self.status()["previously_seen_expired"], 24)
        self.assertEqual([card["id"] for card in self.worker.pending["seller"]], ["500"])
        self.assertEqual(self.rows(), [])
        self.now += 1
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 2)
        self.assertEqual(self.fetch.call_args.args, ("seller", self.item["url"]))
        self.assertEqual([r["item_id"] for r in self.rows()], ["500"])

    def test_prior_page_time_or_recent_first_sighting_never_establishes_age(self):
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("INSERT INTO vinted_home_pages VALUES ('seller', 600, ?)",
                         (json.dumps([{"id": "500"}]),))
        seen = home.activity.save_feed("seller", [self.item], 800, seen_at=1000)
        self.assertEqual(seen, {"500": 1000})
        self.now = 1179
        self.fetch.side_effect = lambda *args: ("page", self.now)
        self.age = {"verified": False}
        self.worker.tick()
        self.assertEqual(self.status()["previously_seen_expired"], 0)
        self.assertEqual([card["id"] for card in self.worker.pending["seller"]], ["500"])
        self.worker.tick()
        self.assertEqual(self.status()["age_unverified"], 1)
        self.assertEqual(self.rows(), [])

    def test_failed_snapshot_does_not_block_current_home_checks(self):
        with patch.object(home.activity, "save_feed", side_effect=sqlite3.OperationalError("busy")):
            self.discover()
        self.assertEqual([row["item_id"] for row in self.rows()], ["500"])

    def test_fourth_new_card_on_a_repeat_heavy_page_reaches_the_outbox(self):
        cards = [dict(self.item, id=str(i), url=f"https://www.vinted.co.uk/items/{i}")
                 for i in range(500, 525)]
        self.worker.examined.update({card["id"]: 990 for card in cards[:20]})

        def listing(_html, identity, observed, *, home_card):
            self.assertEqual(home_card["id"], identity)
            age = {"verified": True, "checked_at": observed,
                   "max_age_seconds": 60 if identity == "521" else 600}
            item = dict(self.item, id=identity, url=f"https://www.vinted.co.uk/items/{identity}")
            return {"reason": "ok", "item": item, "age": age}

        self.fetch.side_effect = lambda *args: ("page", self.now)
        with patch.object(home, "parse_home", return_value={"reason": "ok", "items": cards}), \
             patch.object(home, "parse_listing", side_effect=listing):
            for offset in (0, 1, 6, 11, 16, 21, 32):
                self.now = 1000 + offset
                self.worker.tick()
        self.assertEqual([r["item_id"] for r in self.rows()], ["521"])
        self.assertEqual(self.fetch.call_count, home.PAGE_BUDGET)
        self.assertEqual(self.fetch.call_args.args, ("seller", home.buyer.BASE + "/"))

    def test_recommended_incomplete_listing_can_qualify_on_one_later_check(self):
        self.age = {"verified": False}
        self.discover()
        self.assertEqual(self.rows(), [])

        self.now = 1060
        self.age = {"verified": True, "checked_at": self.now, "max_age_seconds": 70}
        self.fetch.return_value = ("page", self.now)
        self.discover()
        self.assertEqual([r["item_id"] for r in self.rows()], ["500"])
        self.now = 1120
        self.worker.tick()
        self.assertFalse(self.worker.pending["seller"])
        self.assertEqual(len(self.rows()), 1)

    def test_titleless_recommendation_uses_confirmed_listing_title_after_card_rotates(self):
        import vinted_home_feed as feed
        from test_vinted_home_feed import card, home as page, listing, native

        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.scheduled_seconds = 1
        target = listing(catalog_id=13)
        blank_heading = target.replace("<h1>Fitted top</h1>", "<h1> </h1>").replace(
            "<main>", "<main><h1>Unrelated recommendation</h1>"
        )
        pages = iter([
            page(card(title="")), blank_heading,
            page(card("124") + native(id="124", created_at_ts=600)), target,
        ])
        self.fetch.side_effect = lambda role, url: (next(pages), self.now)
        with patch.object(home, "parse_home", side_effect=feed.parse_home), \
             patch.object(home, "parse_listing", side_effect=feed.parse_listing):
            for self.now in (1000, 1001, 1002):
                self.worker.tick()
                self.assertFalse(self.rows())
            self.now = 1006
            self.worker.tick()
        rows = self.rows()
        self.assertEqual([(r["item_id"], r["title"]) for r in rows], [("123", "Fitted top")])
        self.assertEqual(sum("/items/123" in call.args[1] for call in self.fetch.call_args_list), 2)
        self.assertNotIn("123", self.worker.recheck_until)

    def test_titleless_card_cannot_publish_without_target_title_and_only_retries_once(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.scheduled_seconds = 1
        item = dict(self.item, title="  ", home_available=True, home_created_at=990)
        home.parse_home.return_value["items"] = [item]
        home.parse_listing.side_effect = lambda *args, **kwargs: {"item": item, "reason": "ok", "age": self.age}
        for self.now in (1000, 1001, 1002, 1006, 1007, 1012):
            self.worker.tick()
        self.assertFalse(self.rows())
        self.assertFalse(self.worker.pending["seller"])
        self.assertNotIn("500", self.worker.recheck_until)
        self.assertEqual(home.parse_listing.call_count, 2)

    def test_fast_availability_recheck_can_qualify_after_card_rotates(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.scheduled_seconds = 1
        self.fetch.side_effect = lambda role, url: ("page", self.now)
        self.worker.tick()
        self.now = 1001
        self.age["checked_at"] = self.now
        with patch.object(home, "parse_listing", return_value={
            "item": None, "age": self.age, "reason": "availability_unverified",
        }):
            self.worker.tick()
        self.assertFalse(self.rows())
        self.assertEqual(self.worker.pending["seller"][0]["_home_verify_until"], 1121)

        home.parse_home.return_value["items"] = [dict(self.item, id="501", home_available=False)]
        self.now = 1002
        self.worker.tick()
        self.now = 1003
        self.worker.tick()
        self.assertEqual(sum(call.args[1] == self.item["url"] for call in self.fetch.call_args_list), 2)
        self.assertEqual([row["item_id"] for row in self.rows()], ["500"])

    def test_fast_confirmed_unavailable_is_never_rechecked(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.scheduled_seconds = 1
        self.worker.tick()
        self.now = 1001
        with patch.object(home, "parse_listing", return_value={
            "item": None, "age": {"verified": False}, "reason": "unavailable",
        }):
            self.worker.tick()
        self.assertFalse(self.worker.pending["seller"])
        self.assertFalse(self.worker.recheck_until)
        self.assertFalse(self.rows())

    def test_fast_home_keeps_exact_creation_evidence_if_next_card_omits_it(self):
        from test_vinted_home_feed import listing
        from vinted_home_feed import parse_listing

        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.scheduled_seconds = 1
        target = listing("2 min ago", identity="500", id="500", catalog_id=13)
        self.fetch.side_effect = lambda role, url: (target, self.now)
        home.parse_home.return_value["items"] = [dict(self.item, home_created_at=865)]
        self.worker.tick()
        self.worker.next_detail_at["seller"] = 1003
        home.parse_home.return_value["items"] = [self.item]
        self.now = 1001
        self.worker.tick()
        self.assertEqual(self.worker.pending["seller"][0]["_home_verify_until"], 1045)
        self.now = 1003
        with patch.object(home, "parse_listing", side_effect=parse_listing):
            self.worker.tick()
        self.assertEqual([row["item_id"] for row in self.rows()], ["500"])

    def test_inconclusive_recheck_uses_only_spare_slots_and_expires(self):
        self.age = {"verified": False}
        self.discover()
        other = dict(self.item, id="499")
        with patch.object(home, "parse_home", return_value={"reason": "ok", "items": [self.item, other]}):
            self.now = 1060
            self.worker.tick()
        self.assertEqual([c["id"] for c in self.worker.pending["seller"]], ["499", "500"])
        self.worker.pending["seller"].popleft()
        self.now += 1
        self.worker.tick()
        self.assertEqual(self.rows(), [])
        self.now = 1120
        self.worker.tick()
        self.assertFalse(self.worker.pending["seller"])
        self.worker.recheck_until["500"] = self.now + 20
        self.now += 60
        self.worker.tick()
        self.assertFalse(self.worker.pending["seller"])
        self.assertFalse(self.worker.recheck_until)

    def test_removed_listing_does_not_pause_remaining_home_items(self):
        self.worker.tick()
        self.worker.pending["seller"].append(dict(self.item,id="501"))
        self.fetch.side_effect = home.buyer.BuyerError("Gone", status=404, reason="http_error")
        self.now += 1
        self.worker.tick()
        self.assertEqual(self.worker.retry_at["seller"],0)
        self.assertEqual(self.status()["listing_unavailable"],1)
        self.assertEqual(self.worker.pending["seller"][0]["id"],"501")

    def test_listing_redirect_skips_only_item_without_following_or_cooldown(self):
        with patch.object(
            home,
            "parse_home",
            return_value={
                "reason": "ok",
                "authenticated": True,
                "items": [
                    self.item,
                    dict(
                        self.item,
                        id="501",
                        url="https://www.vinted.co.uk/items/501-top",
                    ),
                ],
            },
        ):
            self.worker.tick()
        self.fetch.side_effect = home.buyer.BuyerError(
            "private location must not persist", status=307, reason="listing_redirect"
        )
        self.now += 1
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 2)
        self.assertEqual(self.status()["skipped_redirect"], 1)
        self.assertEqual(self.status()["http_status"], 307)
        self.assertEqual(self.status()["retry_at"], 0)
        self.assertEqual(self.status()["code"], "checked")
        self.assertEqual(
            [item["id"] for item in self.worker.pending["seller"]], ["500"]
        )
        self.assertIn("501", self.worker.examined)
        self.assertNotIn(
            "private location", db.get_parameter("home_monitor_status_seller")
        )
        self.fetch.side_effect = None
        self.now += 1
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 2)
        self.now += home.DETAIL_SPACING_SECONDS - 1
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 3)
        self.assertEqual(len(self.rows()), 1)

    def test_security_or_auth_redirect_still_pauses_role(self):
        for reason in (
            "security_challenge",
            "session_refresh",
            "signin_redirect",
            "home_redirect",
            "redirect",
        ):
            with self.subTest(reason=reason):
                self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
                self.worker.retry_at = dict.fromkeys(home.ROLES, 0)
                self.fetch.side_effect = None
                self.worker.tick()
                self.fetch.side_effect = home.buyer.BuyerError(
                    "private", status=307, reason=reason
                )
                self.now += 1
                self.worker.tick()
                self.assertEqual(self.status()["skipped_redirect"], 0)
                self.assertEqual(self.status()["retry_at"], self.now + 300)
                self.assertFalse(self.worker.pending["seller"])

    def test_age_counts_distinguish_missing_from_old(self):
        self.age = {"verified": False, "checked_at": 1000, "max_age_seconds": None}
        self.discover()
        self.assertEqual(
            (self.status()["age_unverified"], self.status()["age_expired"]), (1, 0)
        )
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.age = {"verified": True, "checked_at": 1000, "max_age_seconds": 240}
        self.discover()
        self.assertEqual(
            (self.status()["age_unverified"], self.status()["age_expired"]), (0, 1)
        )

    def test_rounded_age_at_the_cutoff_is_unconfirmed_and_never_queued(self):
        self.age = {"verified": True, "checked_at": 1000, "min_age_seconds": 120, "max_age_seconds": 180}
        self.discover()
        self.assertEqual((self.status()["age_unverified"], self.status()["age_expired"]), (1, 0))
        self.assertFalse(self.rows())

    def test_older_womens_listing_counts_only_include_verified_strict_age_bounds(self):
        for upper, categories, expected in [
            (220, ["4"], (1, 0, 1, 1)),
            (299, ["4"], (1, 0, 0, 1)),
            (599, ["4"], (1, 0, 0, 0)),
            (220, ["2309"], (0, 0, 0, 0)),
            (None, ["4"], (0, 0, 0, 0)),
        ]:
            with self.subTest(upper=upper, categories=categories):
                self.now = 1000
                self.item["category_ids"] = categories
                self.age = {"verified": upper is not None, "checked_at": 1000, "max_age_seconds": upper}
                self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
                self.discover()
                status = self.status()
                self.assertEqual(tuple(status[key] for key in (
                    "womens_listing_age_checked", "womens_listing_under_3m",
                    "womens_listing_under_5m", "womens_listing_under_10m")), expected)
                self.assertFalse(self.rows())

    def test_source_failure_preserves_only_fixed_detail_code(self):
        with patch.object(
            home,
            "parse_home",
            return_value={"reason": "home_not_authenticated", "items": []},
        ):
            self.worker.tick()
        self.assertEqual(self.status()["detail_code"], "home_not_authenticated")
        self.assertEqual(self.status()["retry_at"], 1300)

    @patch.dict(os.environ, MSJ_HOME_FAST="0")
    def test_fast_home_keeps_unchecked_cards_across_rotation(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.scheduled_seconds = 1
        self.fetch.side_effect = lambda role, url: ("page", self.now)
        original = [dict(self.item, id=str(i), url=f"https://www.vinted.co.uk/items/{i}")
                    for i in range(492, 501)]
        original[-1]["home_created_at"] = 980
        new = [dict(self.item, id=str(i), url=f"https://www.vinted.co.uk/items/{i}")
               for i in range(501, 510)]

        home.parse_home.return_value["items"] = original
        self.worker.tick()
        self.assertEqual(len(self.worker.pending["seller"]), 9)

        self.worker.next_detail_at["seller"] = 1005
        home.parse_home.return_value["items"] = new
        self.now = 1001
        self.worker.tick()
        pending = self.worker.pending["seller"]
        self.assertEqual(len(pending), 18)
        self.assertEqual(pending[0]["id"], "500")
        self.assertEqual(pending[0]["_home_first_seen_at"], 1000)
        self.assertEqual(pending[0]["_home_verify_until"], 1160)
        self.assertEqual(self.fetch.call_count, 2)

        self.now = 1005
        self.age["checked_at"] = self.now
        self.worker.tick()
        self.assertEqual(self.fetch.call_args.args, ("seller", original[-1]["url"]))
        self.assertEqual([row["item_id"] for row in self.rows()], ["500"])

    @patch.dict(os.environ, MSJ_HOME_FAST="0")
    def test_fast_home_retention_is_bounded_and_expires(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.scheduled_seconds = 1
        self.worker.next_detail_at["seller"] = 1200
        self.fetch.side_effect = lambda role, url: ("page", self.now)
        original = [dict(self.item, id=str(i), url=f"https://www.vinted.co.uk/items/{i}",
                         home_created_at=900) for i in range(600, 670)]
        new = [dict(self.item, id=str(i), url=f"https://www.vinted.co.uk/items/{i}")
               for i in range(700, 770)]

        home.parse_home.return_value["items"] = original
        self.worker.tick()
        home.parse_home.return_value["items"] = new
        self.now = 1001
        self.worker.tick()
        pending = self.worker.pending["seller"]
        self.assertEqual(len(pending), home.MAX_ITEMS)
        self.assertTrue({card["id"] for card in original} <= {card["id"] for card in pending})

        self.now = 1080
        self.worker.tick()
        pending = self.worker.pending["seller"]
        self.assertEqual({card["id"] for card in pending}, {card["id"] for card in new})
        self.assertTrue(all(card["_home_verify_until"] == 1181 for card in pending))
        self.assertEqual(self.fetch.call_count, 3)

    @patch.dict(os.environ, MSJ_HOME_FAST="1")
    def test_one_second_backlog_favours_new_cards_with_original_expiry_and_bound(self):
        home.controls.save_target("1")
        self.worker = home.Monitor(clock=lambda: self.now, fetch=self.fetch)
        self.worker.next_detail_at["seller"] = 1200
        self.fetch.side_effect = lambda role, url: ("page", self.now)
        for start in (600, 700):
            home.parse_home.return_value["items"] = [
                dict(self.item, id=str(i), url=f"{home.buyer.BASE}/items/{i}-top")
                for i in range(start, start + 70)
            ]
            self.worker.tick()
            self.now += 1
        pending = self.worker.pending["seller"]
        self.assertEqual(len(pending), home.MAX_ITEMS)
        self.assertEqual([item["id"] for item in list(pending)[:70]],
                         [str(i) for i in range(769, 699, -1)])
        self.now = 1180
        self.worker.tick()
        self.assertEqual(len(self.worker.pending["seller"]), 70)
        self.assertEqual({item["_home_verify_until"] for item in self.worker.pending["seller"]}, {1181})
        self.now = 1181
        self.worker.tick()
        self.assertFalse(self.worker.pending["seller"])
        self.assertFalse(self.rows())

    def test_detail_budget_and_deadline_are_bounded(self):
        with patch.object(
            home,
            "parse_home",
            return_value={
                "reason": "ok",
                "items": [
                    dict(
                        self.item, id=str(i), url=f"https://www.vinted.co.uk/items/{i}"
                    )
                    for i in range(500, 600)
                ],
            },
        ):
            self.worker.tick()
        self.assertEqual(len(self.worker.pending["seller"]), 6)
        self.now = 1030
        self.worker.tick()
        self.assertFalse(self.worker.pending["seller"])
        self.assertEqual(self.fetch.call_count, 1)
        self.now = 1061
        self.worker.tick()
        self.assertEqual(self.fetch.call_count, 2)
        self.assertTrue(all(call.args[0] == "seller" for call in self.fetch.call_args_list))

    def test_global_banwords_and_country_settings_are_preserved(self):
        db.set_parameter("banwords", "fitted|||aviator")
        self.assertFalse(home.global_filters_allow(self.item))
        db.set_parameter("banwords", "")
        db.add_to_allowlist("GB")
        self.assertFalse(home.global_filters_allow(self.item))
        self.assertTrue(home.global_filters_allow(dict(self.item, seller_country="GB")))

    def test_page_read_keeps_role_and_no_solver_or_renewal(self):
        client = Mock(account_role="seller")
        account = SimpleNamespace(
            exclusive=Mock(return_value=nullcontext()),
            connected_client=Mock(return_value=client),
        )
        with patch.object(home, "seller", account), patch.object(
            home, "read_html", return_value=("html", 1000)
        ) as read, patch.object(home, "yield_to_purchase") as priority:
            self.assertEqual(
                home._page("seller", home.buyer.BASE + "/"), ("html", 1000)
            )
        account.connected_client.assert_called_once_with(
            solve_challenges=False, allow_refresh=False
        )
        read.assert_called_once_with(client, home.buyer.BASE + "/")
        self.assertEqual(priority.call_count, 2)
        client.session.close.assert_called_once()

    def test_page_role_mismatch_closes_client_before_read(self):
        client = Mock(account_role="buyer")
        account = SimpleNamespace(
            exclusive=Mock(return_value=nullcontext()),
            connected_client=Mock(return_value=client),
        )
        with patch.object(home, "seller", account), patch.object(
            home, "read_html"
        ) as read, patch.object(home, "yield_to_purchase"), self.assertRaises(
            home.buyer.BuyerError
        ):
            home._page("seller", home.buyer.BASE + "/")
        read.assert_not_called()
        client.session.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
