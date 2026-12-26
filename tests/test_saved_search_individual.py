"""Exercise individual dispatch with a real keyword database and offline workers."""

import os
import unittest
from collections import defaultdict
from concurrent.futures import Future
from contextlib import closing
from itertools import pairwise
from queue import Queue
from unittest.mock import Mock, patch

import requests

import alert_controls
import polling
import resource_controls
import search_settings
import vinted_keywords
from test_search_controls import DatabaseFixture

COUNT = 531
INTERVAL = 5
SLOT = INTERVAL / COUNT
LATENCY = 0.075


class IndividualPollingTests(DatabaseFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        # Check precedence over the previous production discovery flags.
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
        resource_controls.save_rate("0", interval=INTERVAL)
        url = "https://www.vinted.co.uk/catalog?order=newest_first"
        with closing(search_settings.connection()) as conn, conn:
            for parent in range(1, 175):
                conn.execute(
                    "INSERT INTO queries(id,query,last_item,query_name) VALUES(?,?,100,?) "
                    "ON CONFLICT(id) DO UPDATE SET query=excluded.query",
                    (parent, url, f"Search {parent}"),
                )
                # Different parents with identical first URLs must keep independent requests.
                terms = ["jacket" if n <= 2 else f"term{n}" for n in range(parent, COUNT + 1, 174)]
                vinted_keywords.save(conn, parent, url, terms)
            conn.execute(
                "UPDATE vinted_keyword_variants SET primed=1,last_item=100,max_item_id=100,last_check=?",
                (polling.time.time(),),
            )
        self.queries = vinted_keywords.expand(search_settings.active_queries())
        self.assertEqual(len(self.queries), COUNT)
        self.assertEqual(len({q[1] for q in self.queries.values()}), COUNT - 1)
        self.starts = []
        self.inflight = {}
        self.slow = None
        self.enterContext(patch.object(polling, "ThreadPoolExecutor", return_value=Mock(submit=self.submit)))
        self.queue = Queue()
        self.poller = polling.Poller(self.queue)

    def submit(self, fetch, query, count):
        self.assertEqual(self.budget.remaining(), 0)
        self.assertEqual(len(query), 5, "Unexpected shared catalogue request")
        variant = query[4]
        self.assertEqual(query, self.queries[-variant])
        self.assertNotIn(variant, self.inflight, "Overlapping requests for one variant")
        self.starts.append((self.now, variant))
        future = Future()
        future.set_running_or_notify_cancel()
        self.inflight[variant] = (self.now, future)
        return future

    def finish(self):
        for variant, (started, future) in list(self.inflight.items()):
            if variant == self.slow or self.now < started + LATENCY:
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
            self.tick(min(end, self.now + SLOT / 4))

    def test_real_sleep_loop_staggers_every_keyword_independently(self):
        # Run the actual scheduler loop: a fixed 25ms tick would silently cap
        # even an idle worker pool at 40 starts/s instead of 531 in 5 seconds.
        end = self.now + 16

        def sleep(delay):
            self.assertGreaterEqual(delay, 0)
            self.now += max(delay, 0.0001)
            if self.now >= end:
                raise StopIteration
            self.finish()

        with patch.object(polling.time, "sleep", sleep), self.assertRaises(StopIteration):
            self.poller.run()
        self.assertGreaterEqual(len(self.starts), 3 * COUNT)
        self.assertGreaterEqual(self.starts[1][0] - self.starts[0][0], LATENCY - 1e-8)
        self.assertLess(self.starts[1][0] - self.starts[0][0], 0.25)
        self.assertEqual(self.poller.coalesced, 0)
        times = defaultdict(list)
        for t, variant in self.starts:
            times[variant].append(t)
        self.assertEqual(set(times), {-q for q in self.queries})
        for values in times.values():
            self.assertGreaterEqual(len(values), 3)
            self.assertAlmostEqual(values[2] - values[1], INTERVAL, delta=0.025)
        # Independent healthy starts must stay spread across the interval.
        steady = self.starts[COUNT:3 * COUNT]
        self.assertTrue(all(0 < b - a <= 2 * SLOT + 1e-6 for (a, _), (b, _) in pairwise(steady)))
        with closing(search_settings.connection()) as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM vinted_keyword_variants WHERE last_success IS NOT NULL AND error=''"
            ).fetchone()[0], COUNT)
        queued = {row[3] for row in list(self.queue.queue)}
        self.assertEqual(queued, set(times))

    def check_hold(self, status):
        self.tick(self.now)
        self.advance(0.5)
        before = len(self.starts)
        self.assertGreater(before, 5)
        variant = self.starts[-1][1]
        _, future = self.inflight.pop(variant)
        response = requests.Response()
        response.status_code = status
        if status == 429:
            self.budget.pause(82, rate_limited=True)
        else:
            self.budget.pause_auth_refusal(82)
        future.set_exception(requests.HTTPError(response=response))
        deadline = self.now + 82
        self.tick(self.now)
        # Other in-flight successes may arrive after the refusal.
        self.tick(self.now + 1)
        self.tick(deadline - 0.001)
        self.assertEqual(len(self.starts), before)
        self.tick(deadline)
        self.assertEqual(len(self.starts), before + 1)
        self.assertEqual(self.starts[-1][0], deadline)
        self.tick(deadline + LATENCY - 0.001)
        self.assertEqual(len(self.starts), before + 1)
        self.tick(deadline + LATENCY)
        self.advance(5.15)
        resumed = self.starts[before:]
        self.assertGreaterEqual(len(resumed), COUNT)
        self.assertEqual(len({q for _, q in resumed[:COUNT]}), COUNT)
        self.assertEqual(len({q for _, q in self.starts[:COUNT]}), COUNT)
        self.assertTrue(all(b > a for (a, _), (b, _) in pairwise(resumed)))

    def test_429_preserves_deadline_then_restarts_normal_rotation(self):
        self.check_hold(429)

    def test_recurring_429s_cannot_starve_the_same_searches_each_rotation(self):
        # Reproduce repeated windows of 121 good reads and 11 overlapping
        # refusals. Counting starts alone misses keys that always hit a 429.
        successes, refusals = 121, 11
        for window in range(5):
            first = len(self.starts)
            self.tick(self.now)
            self.assertEqual(len(self.starts), first + 1)
            for _ in range(300):
                self.now += SLOT
                if len(self.starts) < first + successes:
                    self.finish()
                # Keep all eleven rejected requests pending until they can
                # report the same 60-second hold in a single scheduler tick.
                self.poller.tick()
                if len(self.starts) == first + successes + refusals:
                    break
            batch = self.starts[first:]
            self.assertEqual(len(batch), successes + refusals)
            self.assertEqual(len({key for _, key in batch}), len(batch))
            self.now += LATENCY
            for _, variant in batch[-refusals:]:
                _, future = self.inflight.pop(variant)
                response = requests.Response()
                response.status_code = 429
                self.budget.pause(60, rate_limited=True)
                future.set_exception(requests.HTTPError(response=response))
            self.tick(self.now)
            self.assertFalse(self.inflight)
            deadline = self.now + 60
            self.tick(deadline - 0.001)
            self.assertEqual(len(self.starts), first + len(batch))
            self.assertEqual(len(self.poller.recent_reads), min(COUNT, (window + 1) * successes))
            self.now = deadline

    def test_403_preserves_deadline_then_restarts_normal_rotation(self):
        self.check_hold(403)

    def test_server_deadline_survives_restart_without_resetting_the_timer(self):
        self.tick(self.now)
        _, future = self.inflight.pop(self.starts[-1][1])
        response = requests.Response()
        response.status_code = 429
        self.budget.pause(149, rate_limited=True)
        future.set_exception(requests.HTTPError(response=response))
        self.tick(self.now)
        deadline = self.now + 149
        self.budget = polling.RequestBudget()
        self.enterContext(patch.object(polling, "budget", self.budget))
        self.poller = polling.Poller(self.queue)
        self.tick(self.now + 10)
        self.tick(deadline - 0.001)
        self.assertEqual(len(self.starts), 1)
        self.tick(deadline)
        self.assertEqual(len(self.starts), 2)
        self.assertNotEqual(self.starts[0][1], self.starts[1][1])

    def test_slow_variant_never_overlaps_or_stops_other_keys(self):
        self.tick(self.now)
        self.advance(0.45)
        self.slow = self.starts[-1][1]
        self.advance(6)
        self.assertIn(self.slow, self.inflight)
        self.assertEqual(sum(v == self.slow for _, v in self.starts), 1)
        self.assertEqual(len({q for _, q in self.starts}), COUNT)
        self.assertGreater(len(self.starts), COUNT + 20)

    def test_repeated_local_timeouts_do_not_stretch_the_five_second_schedule(self):
        self.tick(self.now)
        self.advance(0.45)
        self.slow = self.starts[-1][1]
        for _ in range(2):
            self.advance(3)
            started, future = self.inflight.pop(self.slow)
            future.set_exception(requests.Timeout())
            self.tick(self.now)
            self.advance(2.03)
            retried, _ = self.inflight[self.slow]
            self.assertAlmostEqual(retried - started, INTERVAL, delta=0.025)
        self.assertEqual(len({q for _, q in self.starts}), COUNT)

    def test_owner_pause_drops_pending_results_and_prevents_new_requests(self):
        self.tick(self.now)
        self.advance(0.5)
        self.assertTrue(self.inflight)
        before = list(self.starts)
        queued = self.queue.qsize()
        alert_controls.set_paused("search", True)
        self.tick(self.now + 1)
        self.tick(self.now + 7)
        self.assertEqual(self.starts, before)
        self.assertEqual(self.queue.qsize(), queued)

    def test_explicit_owner_rate_takes_precedence(self):
        resource_controls.save_rate("3", interval=INTERVAL)
        self.tick(self.now)
        self.advance(2)
        self.assertGreaterEqual(len(self.starts), 2)
        for (a, _), (b, _) in pairwise(self.starts):
            self.assertGreaterEqual(b - a, 1 / 3 - 1e-8)
