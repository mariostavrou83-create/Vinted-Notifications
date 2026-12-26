"""Exact keyword coverage, fairness and owner controls at the shared safe pace."""

import os
import unittest
from concurrent.futures import Future
from contextlib import closing
from queue import Queue
from unittest.mock import Mock, patch

import requests

import alert_controls
import polling
import resource_controls
import search_settings
import vinted_keywords
from test_search_controls import DatabaseFixture

COUNT = 53


class IndividualPollingTests(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(
            os.environ, MSJ_INDIVIDUAL_SEARCHES="1", MSJ_SAVED_SEARCH_FEED="1",
            MSJ_SEARCH_SPRINT="1", MSJ_SEARCH_BLENDS="1", MSJ_SEARCH_OPPORTUNITY="1",
            MSJ_FAST_SAVED_ALERTS="1", MSJ_DISCOVERY_SHADOW="0",
        ))
        self.now = 100.0
        self.enterContext(patch.object(polling.time, "monotonic", lambda: self.now))
        self.enterContext(patch.object(polling.time, "time", lambda: 1700000000 + self.now))
        self.budget = polling.RequestBudget()
        self.enterContext(patch.object(polling, "budget", self.budget))
        resource_controls.save_rate("0", interval=5)
        url = "https://www.vinted.co.uk/catalog?order=newest_first"
        with closing(search_settings.connection()) as conn, conn:
            conn.execute("DELETE FROM queries WHERE id>18")
            for parent in range(1, 19):
                conn.execute("UPDATE queries SET query=? WHERE id=?", (url, parent))
                terms = ["jacket" if n <= 2 else f"term{n}" for n in range(parent, COUNT + 1, 18)]
                vinted_keywords.save(conn, parent, url, terms)
            conn.execute(
                "UPDATE vinted_keyword_variants SET primed=1,last_item=100,max_item_id=100,last_check=?",
                (polling.time.time(),),
            )
        self.queries = vinted_keywords.expand(search_settings.active_queries())
        self.assertEqual(len(self.queries), COUNT)
        self.starts, self.inflight = [], {}
        self.slow = None
        self.enterContext(patch.object(polling, "ThreadPoolExecutor", return_value=Mock(submit=self.submit)))
        self.queue = Queue()
        self.poller = polling.Poller(self.queue)

    def submit(self, fetch, query, count):
        self.assertEqual(self.budget.remaining(), 0)
        self.assertEqual(len(query), 5)
        variant = query[4]
        self.assertEqual(query, self.queries[-variant])
        self.assertNotIn(variant, self.inflight)
        self.starts.append((self.now, variant))
        future = Future()
        future.set_running_or_notify_cancel()
        self.inflight[variant] = (self.now, future)
        return future

    def finish(self):
        for variant, (started, future) in list(self.inflight.items()):
            if variant == self.slow or self.now < started + .075:
                continue
            del self.inflight[variant]
            self.budget.server_success(started)
            future.set_result(polling.FetchedPage([], started, self.now))

    def tick(self, at):
        self.now = at
        self.finish()
        self.poller.tick()

    def advance(self, duration):
        end = self.now + duration
        while self.now < end:
            self.tick(min(end, self.now + .05))

    def test_real_sleep_loop_checks_every_keyword_without_coalescing(self):
        end = self.now + 90
        def sleep(delay):
            self.assertGreaterEqual(delay, .005)
            self.now += delay
            if self.now >= end:
                raise StopIteration
            self.finish()
        with patch.object(polling.time, "sleep", sleep), self.assertRaises(StopIteration):
            self.poller.run()
        self.assertGreaterEqual(len(self.starts), 3 * COUNT)
        self.assertEqual(self.poller.coalesced, 0)
        self.assertEqual({v for _, v in self.starts}, {-q for q in self.queries})
        self.assertTrue(all(b[0] - a[0] >= .5 - 1e-8 for a, b in zip(self.starts, self.starts[1:])))
        self.assertEqual({row[3] for row in list(self.queue.queue)}, {-q for q in self.queries})

    def test_repeated_refusals_prioritize_unchecked_keys_and_reduce_rate(self):
        seen = set()
        for cycle in range(3):
            first = len(self.starts)
            self.tick(self.now)
            self.advance(8 * (2 ** cycle))
            while not self.inflight:
                self.tick(self.now + .05)
            batch = self.starts[first:]
            seen.update(v for _, v in batch[:-1])
            variant = batch[-1][1]
            _, future = self.inflight.pop(variant)
            response = requests.Response()
            response.status_code = 429
            self.budget.pause(60, rate_limited=True)
            future.set_exception(requests.HTTPError(response=response))
            self.poller.tick()
            deadline = self.now + 60
            before = len(self.starts)
            self.tick(deadline - .001)
            self.assertEqual(len(self.starts), before)
            self.now = deadline
        self.assertEqual(self.budget.rate_percent, 12)
        self.tick(self.now)
        self.advance(250)
        seen.update(v for _, v in self.starts)
        self.assertEqual(seen, {-q for q in self.queries})

    def test_slow_variant_never_overlaps_or_stops_other_keys(self):
        self.tick(self.now)
        self.advance(.5)
        while not self.inflight:
            self.tick(self.now + .05)
        self.slow = self.starts[-1][1]
        self.advance(60)
        self.assertIn(self.slow, self.inflight)
        self.assertEqual(sum(v == self.slow for _, v in self.starts), 1)
        self.assertEqual({v for _, v in self.starts}, {-q for q in self.queries})
        self.assertGreater(len(self.starts), COUNT)

    def test_owner_pause_drops_pending_results_and_prevents_new_requests(self):
        self.tick(self.now)
        before, queued = list(self.starts), self.queue.qsize()
        alert_controls.set_paused("search", True)
        self.tick(self.now + 1)
        self.tick(self.now + 7)
        self.assertEqual(self.starts, before)
        self.assertEqual(self.queue.qsize(), queued)

    def test_explicit_owner_rate_cannot_remove_the_safety_ceiling(self):
        resource_controls.save_rate("60", interval=1)
        self.tick(self.now)
        self.advance(3)
        self.assertGreaterEqual(len(self.starts), 5)
        self.assertTrue(all(b[0] - a[0] >= .5 - 1e-8 for a, b in zip(self.starts, self.starts[1:])))
