"""Offline integration checks for shared discovery and exact search scheduling."""

import os
import unittest
from concurrent.futures import Future
from contextlib import closing
from itertools import pairwise
from queue import Queue
from unittest.mock import Mock, patch

import requests
from test_search_controls import DatabaseFixture

import alert_controls
import polling
import resource_controls
import search_settings


CATALOG = "https://www.vinted.co.uk/catalog?"
FEED = (0, CATALOG + "order=newest_first")


def listing(ident, term):
    from pyVintedVN.items.item import Item

    return Item({
        "id": ident, "title": f"Vintage {term} jacket",
        "url": f"https://www.vinted.co.uk/items/{ident}-jacket",
        "price": {"amount": "4.00", "currency_code": "GBP"},
    })


class FastPollingTests(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, MSJ_SAVED_SEARCH_FEED="1", MSJ_DISCOVERY_SHADOW="0"))
        self.now = 100.0
        self.enterContext(patch.object(polling.time, "monotonic", lambda: self.now))
        self.enterContext(patch.object(polling.time, "time", lambda: 1700000000 + self.now))
        self.enterContext(patch.object(self.core, "time", polling.time.time))
        self.budget = polling.RequestBudget()
        self.enterContext(patch.object(polling, "budget", self.budget))
        resource_controls.save_rate("0", interval=5)
        # Back the mocked 531-query snapshot with real parent rows, so an
        # invented health write is observable or fails the foreign key check.
        with closing(search_settings.connection()) as conn, conn:
            conn.executemany(
                "INSERT INTO queries(id,query,last_item,query_name) VALUES(?,?,100,?) "
                "ON CONFLICT(id) DO UPDATE SET query=excluded.query",
                [(i, CATALOG + f"search_text=term{i}&order=newest_first", f"Search {i}")
                 for i in range(1, 532)],
            )
            conn.executemany(
                "INSERT INTO listing_frontiers VALUES(?,100,?)",
                [(i, polling.time.time()) for i in range(1, 532)],
            )
        queries = search_settings.active_queries()
        self.exact = {q[0]: q for q in queries}
        self.enterContext(patch.object(search_settings, "active_queries", return_value=queries))
        self.enterContext(patch.object(search_settings, "processing_states",
                                       return_value=search_settings.processing_states()))
        self.starts = []
        self.feeds = []
        self.feed_items = None
        self.exact_items = {}
        self.hold_feed = False
        self.inflight = None
        self.enterContext(patch.object(polling, "ThreadPoolExecutor", return_value=Mock(submit=self.submit)))
        self.queue = Queue()
        self.poller = polling.Poller(self.queue)

    def submit(self, fetch, query, count):
        if self.inflight is not None:
            self.assertTrue(self.inflight.done(), "Started another request before the previous one returned")
        self.assertEqual(self.budget.remaining(), 0)
        self.starts.append((self.now, query[0]))
        self.inflight = future = Future()
        future.set_running_or_notify_cancel()
        items = []
        if query[0] == 0:
            self.assertEqual(query, FEED)
            self.feeds.append(self.now)
            if self.hold_feed:
                return future
            items = self.feed_items
            if items is None:
                # A changing feed, not an empty or stalled source.
                latest = 500 + len(self.feeds)
                items = [listing(latest, "other"), listing(latest - 1, "other")]
        else:
            self.assertEqual(query, self.exact[query[0]])
            items = self.exact_items.get(query[0], [])
        self.budget.server_success(self.now)
        future.set_result(polling.FetchedPage(items, self.now, self.now))
        return future

    def advance(self, seconds):
        for _ in range(round(seconds * 4)):
            self.now += 0.25
            self.poller.tick()

    def wait_for_feed(self):
        for _ in range(41):
            self.poller.tick()
            if self.feeds:
                return
            self.now += 0.25
        self.fail("No shared check during the first ten seconds")

    def assert_exact_results_only(self):
        starts = {(qid, 1700000000 + t) for t, qid in self.starts if qid}
        with closing(search_settings.connection()) as conn:
            health = conn.execute("SELECT query_id,last_attempt,error FROM search_health").fetchall()
        for qid, attempted, error in health:
            self.assertIn((qid, attempted), starts)
            self.assertFalse(error)
        while not self.queue.empty():
            items, qid, url, variant, started = self.queue.get_nowait()
            self.assertIn((qid, started), starts)
            self.assertEqual(url, self.exact[qid][1])
            self.assertIsNone(variant)
            self.assertEqual(items, self.exact_items.get(qid, []))
        return {row[0] for row in health}

    def test_cold_rotation_and_warm_checks_share_the_same_rate_limit(self):
        self.poller.tick()
        self.advance(510)
        self.assertEqual(self.budget.auth_rate, 2)
        self.assertEqual(self.assert_exact_results_only(), set(range(1, 532)))
        self.assertGreaterEqual(len(self.feeds), 100)
        self.assertLessEqual(max(b - a for a, b in pairwise(self.feeds)), 5)
        for (previous, _), (current, _) in pairwise(self.starts):
            self.assertGreaterEqual(current - previous, 1 if previous < 400 else 0.5)

    def test_new_hint_advances_a_primed_search_but_baseline_and_feed_never_alert(self):
        self.budget.auth_rate = 2
        self.feed_items = [listing(101, "term530")]
        self.wait_for_feed()
        self.feed_items = [listing(102, "term531"), *self.feed_items]
        self.advance(10)
        self.assertGreaterEqual(len(self.feeds), 2)
        self.assertNotIn(530, [qid for _, qid in self.starts])
        promoted = [t for t, qid in self.starts if qid == 531]
        self.assertEqual(len(promoted), 1)
        self.assertGreater(promoted[0], self.feeds[1])
        self.assertLessEqual(promoted[0] - self.feeds[1], 5)
        self.assertIn(531, self.assert_exact_results_only())

    def test_only_the_confirmed_exact_result_reaches_the_alert_extractor(self):
        self.feed_items = [listing(101, "other")]
        self.wait_for_feed()
        self.feed_items = [listing(102, "term531"), *self.feed_items]
        verified = listing(102, "term531 confirmed")
        self.exact_items[531] = [verified]
        self.advance(10)
        alerts = Queue()
        while not self.queue.empty():
            self.core.clear_item_queue(self.queue, alerts)
        self.assertEqual(alerts.qsize(), 1)
        with closing(search_settings.connection()) as conn:
            rows = conn.execute("SELECT item_id,query_id,title FROM alert_outbox").fetchall()
            self.assertEqual([tuple(row) for row in rows], [("102", 531, verified.title)])

    def test_slow_feed_prevents_overlap_and_cannot_bank_a_burst(self):
        self.budget.auth_rate = 2
        self.hold_feed = True
        self.wait_for_feed()
        before = len(self.starts)
        self.advance(8)
        self.assertEqual(len(self.starts), before)
        self.hold_feed = False
        self.budget.server_success(self.feeds[0])
        self.inflight.set_result(polling.FetchedPage([], self.feeds[0], self.now))
        self.poller.tick()
        self.advance(2)
        resumed = self.starts[before:]
        self.assertGreaterEqual(len(resumed), 2)
        self.assertTrue(all(b - a >= 0.5 for (a, _), (b, _) in pairwise(resumed)))
        self.assert_exact_results_only()

    def test_owner_pause_stops_shared_and_exact_checks_even_with_a_late_response(self):
        self.hold_feed = True
        self.wait_for_feed()
        before = list(self.starts)
        alert_controls.set_paused("search", True)
        self.advance(1)
        self.budget.server_success(self.feeds[0])
        self.inflight.set_result(polling.FetchedPage([], self.feeds[0], self.now))
        self.advance(12)
        self.assertEqual(self.starts, before)
        self.assert_exact_results_only()

    def test_feed_429_holds_all_checks_without_attributing_failure_to_a_search(self):
        self.budget.auth_rate = 2
        self.hold_feed = True
        self.wait_for_feed()
        before = list(self.starts)
        response = requests.Response()
        response.status_code = 429
        self.budget.pause(120, rate_limited=True)
        self.inflight.set_exception(requests.HTTPError(response=response))
        self.hold_feed = False
        self.poller.tick()
        self.advance(119.75)
        self.assertEqual(self.starts, before)
        self.assert_exact_results_only()
        self.advance(3)
        self.assertGreater(len(self.starts), len(before))
        self.assertGreaterEqual(self.starts[len(before)][0], self.feeds[0] + 120)
        self.assert_exact_results_only()
